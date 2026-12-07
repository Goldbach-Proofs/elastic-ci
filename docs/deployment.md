# Goldbach Elastic CI v4 (`4.0.0-beta.1`) — 生产部署、v3 升级与老缓存导入指南

本指南面向生产运维，完整覆盖：
1. **全新生产部署**（Master + 多实例 `standard` / `grh` Worker + 阿里云 OSS + Nginx TLS + GitHub Merge Train）
2. **从 v3（`3.0.0-frozen`）平滑升级切换**（同机/新机就绪待命，等待 Web 切流至 `/ci/v4/*`）
3. **一次性只读导入老版本缓存**（`mirror.sqlite` 零拷贝挂载 OSS 历史 `.olean` + `/var/cache/goldbach-lean-deps` 本机硬链接秒级复用）
4. **日常滚动升级、热备与常见排障**

> 如需单机无 OSS 小机冒烟，将模板换为 [deploy/master.smoke.toml.example](../deploy/master.smoke.toml.example) 即可。

---

## 1. 环境前置条件

| 节点角色 | 必需组件 | 说明 |
| --- | --- | --- |
| **Master** | Linux (systemd)、`uv`（自动安装 Python 3.14）、`git`、Nginx（生产 TLS） | 无需安装 Node.js、Lean、Docker 或 Jenkins |
| **Worker** | Linux (cgroup v2 + systemd)、`uv`、`lean` `v4.36.0`、`leck` / `leck-worker`、只读 Mathlib + GRH Base 快照目录 | 无需 Git/GitHub Token、OSS AK/SK 或 Node.js |

部署前核对宿主机基础环境：

```bash
stat -fc %T /sys/fs/cgroup     # 期望输出: cgroup2fs
lean --version                 # 期望包含: 4.36.0
leck --version                 # 期望 >= 0.3.6
command -v leck-worker
```

---

## 2. 初始化代码与宿主目录（Master / Worker 通用）

```bash
sudo mkdir -p /opt/goldbach-ci-v4
sudo git clone https://github.com/Goldbach-Proofs/elastic-ci.git /opt/goldbach-ci-v4
cd /opt/goldbach-ci-v4
sudo bash scripts/bootstrap.sh all    # 纯 Master 可传 master，纯 Worker 可传 worker
```

`bootstrap.sh` 会自动完成：
- 安装 `uv`（若缺失）并执行 `uv sync --frozen` 创建 `/opt/goldbach-ci-v4/.venv`（Python 3.14）；
- 创建配置与运行时目录：`/etc/goldbach-ci-v4/workers`、`/var/lib/goldbach-ci-v4/{logs,storage,work,cache,base}`；
- 创建无登录沙箱用户 `goldbach-sandbox`，并预建 `/var/lib/goldbach-ci-v4/cache/leck/{records,objects}`（设置 `0777` 权限以兼容 `root` Worker 与 `goldbach-sandbox` `leck` 双向读写）。

安装 systemd 服务单元：

```bash
sudo cp /opt/goldbach-ci-v4/deploy/systemd/goldbach-ci-master.service /etc/systemd/system/
sudo cp /opt/goldbach-ci-v4/deploy/systemd/goldbach-ci-worker@.service /etc/systemd/system/
sudo systemctl daemon-reload
```

---

## 3. 准备只读基础底座（Mathlib + GRH 805 模块）

每个 Worker 宿主机需在 `/var/lib/goldbach-ci-v4/base/lean` 下放置锁定版本 `v4.36.0` 的只读底座（可由同机共享给该机所有 `standard` / `grh` Worker）：

```text
/var/lib/goldbach-ci-v4/base/
├── BASELINE_IDENTITY                      # 可选，跨机一致的基线标识
└── lean/
    ├── lean-toolchain                     # leanprover/lean4:v4.36.0
    ├── lakefile.toml
    ├── lake-manifest.json
    └── .lake/
        ├── build/lib/lean/                # Main, Statements, Lib/*, New/*, ResearchSupport/* (805 .olean)
        └── packages/                      # Mathlib 及全部依赖 .olean
```

确保 `goldbach-sandbox` 对 `/var/lib/goldbach-ci-v4/base` 全树具备可读权限（目录 `0755`、文件 `0644`）。

---

## 4. 部署 Master 节点

### 4.1 准备配置与密钥

```bash
sudo cp /opt/goldbach-ci-v4/deploy/master.prod.toml.example /etc/goldbach-ci-v4/master.toml
sudo cp /opt/goldbach-ci-v4/deploy/master.env.example       /etc/goldbach-ci-v4/master.env
sudo chmod 600 /etc/goldbach-ci-v4/master.env
```

核对 `/etc/goldbach-ci-v4/master.toml` 关键配置：
- `public_url`：对外可访问地址（如 `https://ci.goldbach.tech`）
- `web_callback_base_url`：Web 接收回调地址（如 `https://www.goldbach.tech/web/ci-v4`）
- `[storage]`：`backend = "oss"`、`oss_bucket`、`oss_endpoint`（杭州同地域优先内网 Endpoint）、`oss_prefix = "maintenance/goldbach-main/ci-v4"`
- `[cache]`：`remote_sync = true`、`max_artifact_upload_mb = 1024`
- `[github_sync]`：`enabled = true`、`repo = "CGandGameEngineLearner/goldbach-proofs"`、`target_branch = "main"`、`dry_run = false`

**四段独立超时预算与资源配额（默认已对齐现网生产 CI 与 Web 公告）**：

| 档位 | CPU / RAM | `cache_fetch` | `dep_compile` | `compile` | `replay` | `job_timeout` | `fsize_mb` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `standard` | `6C / 32G` | `300s` (5m) | `3600s` (60m 预热期) | `3600s` (60m) | `2400s` (40m) | `10800s` (180m) | `1024 MiB` |
| `grh` | `16C / 48G` | `300s` (5m) | `3600s` (60m 预热期) | `3600s` (60m) | `4500s` (75m) | `12600s` (210m) | `1024 MiB` |

> **预热提示**：上线初期冷依赖链路较长，`dep_compile_timeout_s` 默认放宽至 `3600s`；待缓存热起来并稳定运行后，可按需调回 `1800s`（30m）。

在 `/etc/goldbach-ci-v4/master.env`（`chmod 600`）填入密钥：
- `CI_WEB_TOKEN`（必填，>= 16 字符）：与 `goldbach-web` 约定的唯一共享密钥（入站 Bearer 鉴权 + 出站回调 HMAC-SHA256 签名）
- `CI_ADMIN_TOKEN`（可选，>= 8 字符）：`/admin` 面板登录密码（留空首次启动自动生成至 `/var/lib/goldbach-ci-v4/.admin_token`）
- `OSS_ACCESS_KEY_ID` / `OSS_ACCESS_KEY_SECRET`（开启 OSS 且未挂 ECS RAM Role 时必填）
- `CI_JWT_SECRET`：**无需手配**，首次启动自动生成并持久化在 `/var/lib/goldbach-ci-v4/.jwt_secret`（`0600`）
- **GitHub 归档/合入认证**：在 `/etc/goldbach-ci-v4/master.toml` 的 `[github_sync]` 段配置 `app_id`、`installation_id` 与 `private_key_path = "/etc/goldbach-ci/github-app.pem"`（直接复用现网 GitHub App 私钥，自动换取短时 installation token，无需静态 PAT）

### 4.2 启动前自检与拉起 Master

```bash
set -a && source /etc/goldbach-ci-v4/master.env && set +a
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci master check-config --config /etc/goldbach-ci-v4/master.toml

sudo systemctl enable --now goldbach-ci-master
sudo systemctl status goldbach-ci-master --no-pager
curl -s http://127.0.0.1:8780/healthz
```

### 4.3 配置 Nginx HTTPS 反向代理

参考 [deploy/nginx.conf.example](../deploy/nginx.conf.example)：
- `client_max_body_size 1024M;`（与 `max_artifact_upload_mb = 1024` 对齐）
- `proxy_request_buffering off;`
- `proxy_read_timeout 65s;`（兼容 Worker 长轮询 `lease?wait=20`）

---

## 5. 从 v3（`3.0.0-frozen`）升级：一次性只读导入老版本缓存

> **核心安全原则**：老版本 CI 的数据库（`mirror.sqlite`）与本机老缓存目录（`/var/cache/goldbach-lean-deps`）**绝不写回、绝不与 CI v4 共享可写目录**，统一通过 `import-legacy-cache` 命令以**纯只读模式**一次性导入预热。

### 5.1 原理与两种复用路径（可单独使用，也可一条命令同时执行）

1. **OSS 老缓存零拷贝挂载（`--mirror-db`）**：
   - 使用 SQLite `mode=ro` + `backup()` API 安全拍摄只读快照（绝不锁写正在运行的老服务）；
   - 精确复现旧版 `lean_dep_cache`（`threads in (6, 16)`）缓存键并与 CI v4 缓存键对齐；
   - 默认将命中条目的老 OSS 路径（`maintenance/goldbach-main/cache-pool/v1/main/...`）**直接登记进 CI v4 `artifact_cache`**（零对象拷贝、零带宽开销），弹性 Worker 即可直接预签名下载；如需同步复制到 CI v4 repo-path 目录，可追加 `--oss-copy`（走阿里云 OSS 服务端 `CopyObject`，零宿主机流量）。
2. **本机老缓存目录硬链接秒级复用（`--local-legacy-dir` + `--target-local-cache`）**：
   - 只读扫描生产机已有的 `/var/cache/goldbach-lean-deps/{legacy_key}.olean`（约 155–167 GiB）；
   - 同文件系统下直接**硬链接**到 `/var/lib/goldbach-ci-v4/cache/olean/{v4_key}.olean`（零额外占盘、几秒完成；跨分区自动降级复制，如需强制独立副本可加 `--copy-local`），本机 Worker 立刻 0ms 命中，连 OSS 下载都省了！

### 5.2 标准操作步骤

```bash
# 确认 Master 已至少同步一次 proof-repo.git（或显式传入 --sources-dir /path/to/GBPF-DepRebuild/lean）
set -a && source /etc/goldbach-ci-v4/master.env && set +a

# 第 1 步：纯只读 --dry-run，查看命中率与体积（不改 DB、不写磁盘、不调 OSS）
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci master import-legacy-cache \
  --config /etc/goldbach-ci-v4/master.toml \
  --base-dir /var/lib/goldbach-ci-v4/base \
  --mirror-db /var/lib/goldbach-ci-cache-mirror/mirror.sqlite \
  --local-legacy-dir /var/cache/goldbach-lean-deps \
  --target-local-cache /var/lib/goldbach-ci-v4/cache \
  --dry-run

# 第 2 步：确认命中率符合预期后，去掉 --dry-run 正式导入
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci master import-legacy-cache \
  --config /etc/goldbach-ci-v4/master.toml \
  --base-dir /var/lib/goldbach-ci-v4/base \
  --mirror-db /var/lib/goldbach-ci-cache-mirror/mirror.sqlite \
  --local-legacy-dir /var/cache/goldbach-lean-deps \
  --target-local-cache /var/lib/goldbach-ci-v4/cache
```

> 若 CI v4 部署在新机器（本地没有 `/var/cache/goldbach-lean-deps`），只传 `--mirror-db /path/to/mirror.sqlite` 即可零拷贝挂载全部 OSS 存量 `.olean`；若只需预热本机磁盘，也可只传 `--local-legacy-dir` + `--target-local-cache`。命令完全幂等，可重复执行。

---

## 6. 部署与扩容 Worker 节点

### 6.1 配置公共 `worker.toml`

```bash
sudo cp /opt/goldbach-ci-v4/deploy/worker.toml.example /etc/goldbach-ci-v4/worker.toml
```

核心默认行为：
- **本地共享缓存并排布局**：同机所有 Worker 共享 `/var/lib/goldbach-ci-v4/cache`，`olean/{cache_key}.olean` 与 `{cache_key}.leck.tar.gz` **同名并排**存放（与 OSS `artifacts/<Module/Path>/{cache_key}.{olean,leck.tar.gz}` 一致），`leck/{records,objects}` 为 Leck 独立活动存储。
- **自适应并发与 OOM 断点阶梯降级**：默认 `max_parallel_modules = 4`、`oom_backoff_ladder = [[4,4], [4,2], [2,2], [1,2], [1,1]]`。任一模块 OOM 自动保留已编完模块的 `.olean`，回收同批进程并降级续编，仅 `1j 1t` 仍 OOM 才判 `REJECTED (oom_killed)`。

### 6.2 签发无状态 Worker JWT

可通过 `/admin` 面板（`JWT 签发` 页签）或 Master CLI 签发：

```bash
set -a && source /etc/goldbach-ci-v4/master.env && set +a

# standard 节点
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci master issue-token \
  --config /etc/goldbach-ci-v4/master.toml \
  --worker-id std-1 --tier standard --trust trusted --days 180 \
  | sudo tee /etc/goldbach-ci-v4/workers/std-1.env >/dev/null

# grh 节点
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci master issue-token \
  --config /etc/goldbach-ci-v4/master.toml \
  --worker-id grh-1 --tier grh --trust trusted --days 180 \
  | sudo tee /etc/goldbach-ci-v4/workers/grh-1.env >/dev/null

sudo chmod 600 /etc/goldbach-ci-v4/workers/*.env
```

> 若系统 `lean` / `leck` 位于非标准路径（例如 `/root/.elan/bin`），可在 `/etc/goldbach-ci-v4/worker.toml` 写绝对路径或在 `/etc/goldbach-ci-v4/workers/*.env` 补充 `PATH=...` 与 `ELAN_HOME=...`。

### 6.3 Worker 自检与拉起待命

```bash
set -a && source /etc/goldbach-ci-v4/workers/std-1.env && set +a
/opt/goldbach-ci-v4/.venv/bin/goldbach-ci worker check --config /etc/goldbach-ci-v4/worker.toml

sudo systemctl enable --now goldbach-ci-worker@std-1 goldbach-ci-worker@grh-1
```

打开 `https://<master>/admin` 确认所有 Worker 在线、Base 快照与 Git 同步正常，即可静待 `goldbach-web` 发版将流量切至 `/ci/v4/*`！

---

## 7. v3 → v4 生产切流与回滚清单

1. **切流前**：按第 2–6 节拉起 CI v4 Master + Workers，跑完 `import-legacy-cache`，确认 `/healthz`、`GET /api/public/v1/status`、`/admin` 节点列表全部健康。
2. **Web 发版切流**：在 `goldbach-web` 配置 `CI_BASE_URL=https://ci.goldbach.tech`（走 `/ci/v4/*`）与同一 `CI_WEB_TOKEN` 并发布；旧版 v3 节点完成在途作业后停止拉单并下线（源码冻结在 `frozen` 分支 / Release `3.0.0-frozen`）。
3. **观察要点**：
   - 查看 `/admin` 作业分页列表与弹窗日志，核对 `cache_hits`、OOM 降级日志（`[OOM-BACKOFF]`）、Leck 重放耗时及 `Outbox` 待投递数为 `0`；
   - 确认新通过的证明在 OSS `maintenance/goldbach-main/ci-v4/artifacts/...` 下同时生成 `.olean` 与 `.leck.tar.gz`，且 Merge Train 正常提 PR 合入主仓。
4. **预热期结束后**：将 `/etc/goldbach-ci-v4/master.toml` 中 `dep_compile_timeout_s` 从 `3600` 按需调整回 `1800` 并 `systemctl restart goldbach-ci-master`（<1s 无感重启，不影响在途 Worker）。

---

## 8. 日常滚动升级、按 Tag 发布/回滚与运维交接

### 8.1 一条命令升级或回滚（支持 Branch / Release Tag）

`scripts/update.sh` 已内置校园网代理兼容（`git fetch` 走 `master.env` 中的代理，`uv sync --frozen` 自动直连 PyPI 镜像）、`check-config` 预检与平滑重启：

```bash
# 1. 升级到最新 main（同时更新 Master 和所有 Worker）
sudo bash /opt/goldbach-ci-v4/scripts/update.sh

# 2. 精准升级或回滚到指定 Release Tag（如 4.0.0-beta.2）
sudo bash /opt/goldbach-ci-v4/scripts/update.sh --ref 4.0.0-beta.2

# 3. 仅改了 Master / 前端 UI（未改 Worker 代码），只重启 Master（<1s 无感，在途 Worker 不受影响）
sudo bash /opt/goldbach-ci-v4/scripts/update.sh --ref 4.0.0-beta.2 --role master
```

> **什么时候需要重启 Worker？**  
> - 只改了 `master/` 或 `ui/`（前端面板、状态页、调度/归档接口）：`--role master` 即可，<1s 完成；  
> - 改了 `worker/`、`shared/` 或 `pyproject.toml` 版本/依赖：用默认 `--role all`（systemd 配置了 `KillMode=process` + `TimeoutStopSec=3600`，会等在途证明跑完再平滑重启）。

### 8.2 生产机（`goldbach-main-ci`）现状与交接清单

- **运行中服务**：`goldbach-ci-master`、`goldbach-ci-worker@std-1`、`goldbach-ci-worker@grh-1`、`goldbach-ci-v4-tunnel`（`-R 127.0.0.1:8780:127.0.0.1:8780 xupt-ci-tunnel@47.108.30.3`）。
- **查看集群状态页与管理台**：
  - 临时本机单跳：`ssh -N -L 18780:127.0.0.1:8780 goldbach-web` → 浏览器打开 `http://127.0.0.1:18780/`（状态页）与 `/admin`（密码见 `/var/lib/goldbach-ci-v4/.admin_token` 或 `master.env` 中自定义 `CI_ADMIN_TOKEN`）；
  - 公网接入：在 `goldbach-web` Nginx 配置 `ci.goldbach.tech` → `http://127.0.0.1:8780`。
- **老 CI 下线后的收尾动作**：
  1. Web 切流稳定、老 CI 在途作业清空后，停用旧 `goldbach-ci-control-plane-ingress.service` / `goldbach-ci-site-runner.service` / Jenkins 容器；
  2. 按 48C/251G 宿主机余量横向增开 `std-2` ~ `std-4`（`issue-token` → `systemctl enable --now goldbach-ci-worker@std-2`）；
  3. 确认不再回滚 v3 后，若需清理 `/opt/goldbach-ci`，**先将 `/opt/goldbach-ci/toolchains/lean-4.36.0` 与 `/etc/goldbach-ci/github-app.pem` 迁到 `/opt/goldbach-ci-v4/` 和 `/etc/goldbach-ci-v4/` 并更新配置路径**，其余旧目录与 `/var/cache/goldbach-lean-deps` 均可安全删除（`/var/lib/goldbach-ci-v4/{base,cache}` 已硬链接独立保有 inode，删旧目录不受影响）。

### 8.3 SQLite 热备与 Prometheus 监控

- **SQLite 热备**（禁止直接 `cp` 写入中的 WAL 文件）：
  ```bash
  sqlite3 /var/lib/goldbach-ci-v4/master.sqlite ".backup '/backup/master-$(date +%F).sqlite'"
  ```
- **Prometheus**：采集 `GET /metrics`（`goldbach_ci_jobs_submitted_total`、`goldbach_ci_jobs_finished_total`、`goldbach_ci_workers_online`、`goldbach_ci_queue_depth`）。

### 8.4 常见问题排查

| 现象 | 排查命令 / 原因 |
| --- | --- |
| Worker 启动即报 `HTTP 401` | 核对 `CI_WORKER_JWT` 是否过期或与 Master `.jwt_secret` 不一致 |
| `worker check` 报 `systemd-run` 失败 | 确认宿主机启用 cgroup v2 且 `goldbach-sandbox` 对 `base_dir` / `lean` / `leck` 有读/执行权限 |
| `leck` 报权限拒绝（`Permission denied`） | 确认 `/var/lib/goldbach-ci-v4/cache/leck/{records,objects}` 存在且 `chmod 0777` |
| 作业出现 `dep_compile_timeout` | 确认是否已跑 `import-legacy-cache`，并在预热期保持 `dep_compile_timeout_s = 3600` |
| Web 收不到回调 | 查看 `/admin` `Outbox 待投递回调` 及 `journalctl -u goldbach-ci-master -n 100`，核对 `web_callback_base_url` 与 `CI_WEB_TOKEN` |
