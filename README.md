# Goldbach Elastic CI v4 (`goldbach-ci` `4.0.4`)

面向 **Goldbach-Proofs** 平台的独立、解耦 Lean 4（`v4.36.0`）形式化证明分布式核验系统。

与旧版（已归档至 `frozen` 分支 / Release `3.0.0-frozen`）Jenkins / Docker / SSH 紧耦合架构彻底切割，CI v4 采用**纯 Python 3.14（`uv` 管理）+ 单体 FastAPI Master + 纯出站 Zero-Git Worker + `systemd-run` cgroup v2 硬隔离 + `leck` 独立内核重放**，内建 Vue 3 状态与运维管理面板。

---

## 核心特性

- **原生 `/ci/v4/*` 推模式解耦 Web 控制面**：Web 仅通过 4 个 REST 接口提交/查询/拉日志/取消（同时保留 `/ci/v2/*` 兼容路由别名），Master 通过持久化 SQLite `web_outbox` + HMAC-SHA256 签名回调推送状态跃迁与 GitHub PR 归档结果。
- **Policy v4 毫秒级静态预检（Master 入口）**：强制标准 `.tar.gz` 证明树、单文件 `<= 128 KiB`、全包 `<= 64` 文件 / `<= 8 MiB`、嵌套 `<= 3` 层、LF UTF-8、无禁用词、入口可达无环 DAG、仅允许引用已合入主干的 `Conjectures.*` 模块（闭包 `<= 32`）。
- **Zero-Git / Zero-OSS-Key Worker + 自适应 OOM 降级并发**：
  - Worker 不持有 Git/GitHub 凭据与 OSS AK/SK，仅凭无状态 HS256 JWT 出站连接 Master。
  - DAG 编译默认以 **`4j 4t`** 起步，按剩余可并发模块动态平分 cgroup v2 `MemoryMax`；任一模块 OOM 时**保留已编完模块进度**，自动顺梯降级 **`4j 4t → 4j 2t → 2j 2t → 1j 2t → 1j 1t`** 续编，仅在 `1j 1t` 仍 OOM 时才返回 `REJECTED (oom_killed)`。
- **`.olean` + `.leck.tar.gz` 同名并排缓存（本地 + OSS）与老缓存零拷贝复用**：
  - OSS 按 repo 路径 + 缓存键存放 `maintenance/goldbach-main/ci-v4/artifacts/<Module/Path>/{cache_key}.olean` 与 `{cache_key}.leck.tar.gz`（Leck 产物读写严格限定 `trusted` Worker）。
  - Worker 本地共享缓存同样并排存放 `/var/lib/goldbach-ci-v4/cache/olean/{cache_key}.{olean,leck.tar.gz}`，与 Leck 活动目录 `cache/leck/{records,objects}` 严格隔离。
  - 提供一次性只读导入命令 `goldbach-ci master import-legacy-cache`，可直接从旧 CI `mirror.sqlite` 零拷贝挂载存量 OSS `.olean`，并将本机 `/var/cache/goldbach-lean-deps` 硬链接复用到新缓存目录（零重编、零额外占盘）。
- **四段独立超时预算 + 沙箱内核加固 + 可控内存超售**：`cache_fetch`（`5m`）、`dep_compile`（`90m`）、`compile`（`90m`）、`replay`（`90m`）独立计费，总硬限 `270m`，`fsize_mb` / `max_artifact_upload_mb = 1024 MiB`；沙箱内置 **128 MiB 栈上限**（`LimitSTACK` + `--tstack=131072` + `RUST_MIN_STACK`）、`TasksMax=4096`、`LimitCORE=0`，并支持通过 `sandbox_slice` + `sandbox_swap_mb` 接入宿主机 `goldbach-ci-workers.slice` 与 `zstd` ZRAM 护栏实现可控超售（详见 [docs/deployment.md](docs/deployment.md) §6.4）。
- **零 Node.js 生产部署**：Vue 3 管理面板（支持服务端分页、搜索、弹窗详情、实时日志与节点管理）已预编译至 `src/goldbach_ci/master/static/`，生产服务器只需 Python + `uv`。

---

## 文档导航

| 文档 | 面向读者 | 内容摘要 |
| --- | --- | --- |
| [docs/deployment.md](docs/deployment.md) | 运维与部署人员 | **生产部署、v3→v4 升级切换、老缓存只读导入（`mirror.sqlite` + 本地目录硬链接）、Nginx/systemd 模板、滚动升级与排障** |
| [docs/web-api-spec.md](docs/web-api-spec.md) | `goldbach-web` 后端与前端开发者 | 对外 `/ci/v4/*` API 与 Webhook 完整规范、HMAC 验签代码、`status × phase` 状态矩阵与错误码表 |
| [docs/architecture.md](docs/architecture.md) | CI 开发者 / 架构师 | 系统架构、Worker 7 端点协议、超时预算、缓存自愈、cgroup v2 沙箱、SQLite 5+1 表与 Merge Train |
| [AGENTS.md](AGENTS.md) | AI Agent 与代码贡献者 | 目录职责、开发红线、前端重编译规范、测试命令与跨仓契约检查点 |

---

## 快速本地验证（开发机）

前置条件：已安装 [`uv`](https://docs.astral.sh/uv/)（Python 3.14 由 `uv` 自动拉取）。

```bash
# 1. 同步 Python 3.14 虚拟环境与开发依赖
uv sync --extra dev

# 2. 静态代码检查
uv run ruff check src tests tools

# 3. 运行全部单元测试与端到端异步集成测试
uv run pytest -v
```

---

## CLI 命令速查

```bash
# Master
goldbach-ci master check-config        --config /etc/goldbach-ci-v4/master.toml [--no-remote]
goldbach-ci master run                 --config /etc/goldbach-ci-v4/master.toml [--dev]
goldbach-ci master issue-token         --config /etc/goldbach-ci-v4/master.toml \
                                       --worker-id std-1 --tier standard --trust trusted --days 180
goldbach-ci master import-legacy-cache --config /etc/goldbach-ci-v4/master.toml \
                                       --base-dir /var/lib/goldbach-ci-v4/base \
                                       --mirror-db /var/lib/goldbach-ci-cache-mirror/mirror.sqlite \
                                       --local-legacy-dir /var/cache/goldbach-lean-deps \
                                       --target-local-cache /var/lib/goldbach-ci-v4/cache \
                                       [--dry-run] [--oss-copy] [--copy-local]

# Worker
goldbach-ci worker check               --config /etc/goldbach-ci-v4/worker.toml
goldbach-ci worker run                 --config /etc/goldbach-ci-v4/worker.toml [--skip-preflight]
```

> 敏感密钥（`CI_WEB_TOKEN`、`CI_ADMIN_TOKEN`、`CI_WORKER_JWT`、`OSS_ACCESS_KEY_*`）**严禁写入 TOML 或命令行参数**，统一通过 `chmod 600` 的 `.env` 文件与 systemd `EnvironmentFile=` 注入；GitHub 归档认证直接复用 GitHub App 私钥 `.pem` 文件（`chmod 600`）。`CI_JWT_SECRET` 默认由 Master 首次启动自动生成并持久化在 `<db_dir>/.jwt_secret`。

---

## Linux 生产部署速览

完整步骤（含从 v3 `3.0.0-frozen` 切换升级、老缓存只读导入与回滚要点）见 **[docs/deployment.md](docs/deployment.md)**：

```bash
# 1. 拉取主干并初始化运行环境、goldbach-sandbox 用户与共享目录
sudo mkdir -p /opt/goldbach-ci-v4
sudo git clone https://github.com/Goldbach-Proofs/elastic-ci.git /opt/goldbach-ci-v4
cd /opt/goldbach-ci-v4
sudo bash scripts/bootstrap.sh all

# 2. 复制并填写生产配置与密钥（chmod 600）
sudo cp deploy/master.prod.toml.example /etc/goldbach-ci-v4/master.toml
sudo cp deploy/master.env.example       /etc/goldbach-ci-v4/master.env
sudo cp deploy/worker.toml.example      /etc/goldbach-ci-v4/worker.toml
sudo chmod 600 /etc/goldbach-ci-v4/master.env

# 3. 预检 Master 配置（验证 DB、OSS、GitHub PAT 全链路）
set -a && source /etc/goldbach-ci-v4/master.env && set +a
.venv/bin/goldbach-ci master check-config --config /etc/goldbach-ci-v4/master.toml

# 4. （从 v3 升级时推荐）一次性只读导入老版本 OSS 索引与本机 .olean 缓存（先 --dry-run 确认命中率）
.venv/bin/goldbach-ci master import-legacy-cache \
  --config /etc/goldbach-ci-v4/master.toml \
  --base-dir /var/lib/goldbach-ci-v4/base \
  --mirror-db /var/lib/goldbach-ci-cache-mirror/mirror.sqlite \
  --local-legacy-dir /var/cache/goldbach-lean-deps \
  --target-local-cache /var/lib/goldbach-ci-v4/cache \
  --dry-run

# 5. 安装 systemd 单元、签发 Worker JWT 并拉起服务
sudo cp deploy/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now goldbach-ci-master

.venv/bin/goldbach-ci master issue-token --config /etc/goldbach-ci-v4/master.toml \
  --worker-id std-1 --tier standard --trust trusted --days 180 \
  | sudo tee /etc/goldbach-ci-v4/workers/std-1.env >/dev/null
.venv/bin/goldbach-ci master issue-token --config /etc/goldbach-ci-v4/master.toml \
  --worker-id grh-1 --tier grh --trust trusted --days 180 \
  | sudo tee /etc/goldbach-ci-v4/workers/grh-1.env >/dev/null
sudo chmod 600 /etc/goldbach-ci-v4/workers/*.env
sudo systemctl enable --now goldbach-ci-worker@std-1 goldbach-ci-worker@grh-1

# 6. 日常滚动升级
sudo bash /opt/goldbach-ci-v4/scripts/update.sh
```

---

## 前端面板二次开发（仅开发机需要 Node.js >= 24）

```bash
cd ui
npm install
npm run dev    # 本地热更新，自动代理 /api /ci /healthz 到 127.0.0.1:8780
npm run build  # vue-tsc --noEmit && vite build -> 输出到 src/goldbach_ci/master/static/
```
