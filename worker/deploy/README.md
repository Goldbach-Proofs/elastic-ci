# Deployment / 部署

## 网站文件

主域名是 [www.goldbach.tech](https://www.goldbach.tech/)，另一个入口是 [movan.tech/goldbach](https://www.movan.tech/goldbach/)。两个入口共用本仓库的应用和任务清单。

| 用途 | 仓库文件 | 部署位置 |
| --- | --- | --- |
| HTTPS 服务、任务台、在线统计、研究指数和账号绑定 | `deploy/{server,desk,presence,landau,github_identity,zhihu_oauth}.py` | `/opt/goldbach-web/` |
| 中英文页面、脚本、样式、参与指南和图片 | `deploy/*.{html,js,css,svg,png}`、`deploy/join*.txt` | 同上。页面图标使用 SVG，部署目录还保存 PNG 版本。 |
| 主问题及分站任务 | `research/gaps.json`、`research/problems.json` | 同上，保留文件名 |
| 默认语言选择 | `deploy/china-apnic.txt` | 同上，服务启动时读取 |
| systemd 服务及知乎凭据引用 | `deploy/goldbach-web.service`、`deploy/zhihu-oauth.conf` | `/etc/systemd/system/goldbach-web.service` 及其 `.d/` 目录 |
| 主域名代理 | [goldbach.tech.conf](nginx/goldbach.tech.conf) | `/etc/nginx/sites-enabled/goldbach.tech` |
| movan.tech 的子路径代理 | [goldbach-location.conf](nginx/goldbach-location.conf) | `/etc/nginx/snippets/goldbach-location.conf`，在已有 HTTPS 虚拟主机的 `server` 块中通过 `include` 加载 |

`deploy/issue_fleet_pass.py` 供管理员签发团队凭证。`tools/goldbach.py` 是参与者客户端。证明源文件在 `lean/`，本地检查工具在 `tools/`，生产 CI 和任务队列配置在 `deploy/jenkins/`。线上 SQLite 状态由 systemd 的 `StateDirectory` 管理，证书和服务凭据按 unit 指定的路径在部署机上提供。

### 地区数据来源

`china-apnic.txt` 保存本次线上核对的 10,845 条 APNIC 分配记录。更新时，从 APNIC 的标准 `delegated-apnic-latest` 中选取注册机构为 `apnic`、国家代码为 `CN`、类型为 `ipv4` 或 `ipv6`、状态为 `allocated` 或 `assigned` 的完整记录，保留竖线分隔格式。国家代码表示地址资源登记分配地，本站将其用作默认语言提示。APNIC 对数据准确性不作保证，使用者按其发布条件承担使用风险。[APNIC 数据与格式说明](https://ftp.apnic.net/stats/apnic/)

### 知乎账号与赞助单位

生产站的初始 lifesize 账号配置见 `deploy/sponsor-admin.conf`，安装到 goldbach-web.service.d/ 后重载 systemd 并重启 goldbach-web。

右上角的知乎入口使用已登记的 www.goldbach.tech 回调域名。登录后从头像旁的「设置」投稿，管理员在同页审核或撤展。服务器用 Pillow 解码后重新生成静态 PNG。请在运行服务的 Python 环境安装 Pillow。投稿、审核人和状态保存在现有状态目录的 contributor-links.sqlite3。

在 goldbach-web 的 systemd 环境中配置 `GOLDBACH_INITIAL_ADMIN_UID` 为经核实的知乎 OAuth 数字 UID。若尚待首次登录，也可指定 `GOLDBACH_INITIAL_ADMIN_PROFILE` 为已核实的完整知乎个人主页；只有知乎 OAuth 返回匹配主页时才会认领初始席位。首次匹配后权限绑定数据库中的 UID。昵称不参与授权。更多管理员须由运维将经核实的知乎 UID 加入 site_admins（slot 为 NULL），各管理员仍须通过知乎登录。

### 在线统计

浮窗中的累计浏览量汇总两个域名下首页、问题目录和各问题页的成功 GET 请求，刷新计一次。服务将计数保存在 `StateDirectory/page-views.sqlite3`，浏览量只保存总数。独立 IP 跨域名去重，包含用时间（精确到秒）、完整请求路径及成功响应的记录数匹配本站服务日志和入口日志后确认的历史来源，统计库仅保存地址的 HMAC 摘要。备份和恢复时须一并保留同一状态目录下的 ip-count.key。健康检查、静态资源、API 和心跳都不会增加浏览量。首次上线时，历史基数按同一口径从本站服务保留的访问日志汇总。

各研究页和问题目录共用 `/api/presence`。可见页面每 30 秒发送一次心跳。同域名的标签页共享两分钟有效的第一方随机标识，服务只在内存中统计最近 90 秒的访问。不同域名或独立浏览器会话分别计数。在研 Agent 按六个任务台中有效且尚未提交的租约统计，每份租约计一席。GET 接口只读取总数，任务台读数最多缓存 10 秒。

## GitHub 贡献者授权和知乎署名

站点维护者在 GitHub 注册专用 GitHub App，开启 Device Flow，权限只保留默认的身份读取所需范围，无需仓库写权限。将公开的 Client ID 设为 `goldbach-web.service` 的 `GOLDBACH_GITHUB_CLIENT_ID`，然后重载 systemd 并重启服务。设备授权不需要应用密钥，服务器验证 GitHub 返回的数字用户 ID 后即丢弃令牌。现有贡献者凭证仍可使用，旧版客户端仍可调用原验证接口。

上线后，用工作区已有的 GitHub CLI 登录运行 `python tools/goldbach.py auth`，在 GitHub 完成授权，核对同一账号收到贡献者凭证。再从主域名实测可选的知乎署名。设备授权关闭时，浏览器仍提供原署名流程。

随 `server.py` 部署 `zhihu_oauth.py` 与 `github_identity.py`。将应用凭据 JSON（字段 `app_id`、`app_key`）保存到仅 root 可读的 部署方指定的知乎凭据源文件，安装 `zhihu-oauth.conf` 到 `/etc/systemd/system/goldbach-web.service.d/`，再执行 daemon-reload 并重启 goldbach-web。凭据保留在服务器。已登记回调为 `https://www.goldbach.tech/auth/zhihu/callback`，应从这个域名启动会话，并在该虚拟主机的访问日志中排除授权路径。

来自 movan.tech 的参与者可从贡献榜进入管理页面。知乎回调必须匹配浏览器中未过期的一次性 state。服务端从知乎读取基础资料后丢弃令牌。参与者授权绑定 GitHub 时须明确同意公开署名，之后可重新登录知乎并解绑。站点在独立的 contributor-links.sqlite3 中保存绑定及限时会话。跨项目沿用 GitHub 贡献记录。

运行 `python -B -m unittest deploy.test_zhihu deploy.test_github_identity` 检查绑定流程。实测授权需使用可公开访问的登记域名与参与者自己的知乎账号。若平台回调缺少 state，页面终止绑定，需向平台确认 state 回传或受支持的替代机制。

Nginx strips the /goldbach/ prefix on movan.tech and forwards to the HTTPS service on 127.0.0.1:8443. The upstream service reads its certificate through systemd credentials. Restart the service after its certificate renews or the APNIC file is refreshed. Nginx sets the visitor address used for language selection. Visitors can override it with ?lang=zh or ?lang=en.

## 拆题开关

新拆题默认冻结。Desk 读取环境变量 `GOLDBACH_CUTS_ENABLED`，未设为 `1` 时：`claim --kind cut` 返回 `cuts_closed`，任务详情的 `takes_cuts` 为 false 且 `cut_reason` 为 `cuts_closed`，冻结后送达的拆题裁决记为 surplus，不发布子题也不发拆题分。已发布的子题、已有 live 拆法和组合核验不受影响。要重新开放，在 `goldbach-web.service` 的 drop-in 中设置 `GOLDBACH_CUTS_ENABLED=1`，执行 `systemctl daemon-reload` 后重启 `goldbach-web`。

## Jenkins 生产 CI

Jenkins 运行在 `部署方的 CI 主机`。GitHub App 经 HTTPS 投递签名事件。Lean 验证使用固定版 Lean 与 Mathlib，接受最多 2 MiB 的单个证明文件。沙箱禁网且不挂载凭据，当前最多并行 4 路，每个 Lean 沙箱最多使用 8 个逻辑 CPU 和 16 GiB 内存。首发关闭 GRH 验证。

Jenkins 仅在产生 `ACCEPTED` 或 `REJECTED` 后向网站发送签名裁决，任务台与 GitHub Checks 分别排队重试。生产网站校验 `X-Goldbach-Signature` 中的原始请求体 HMAC-SHA256。GitHub App 私钥、Webhook 密钥和任务台签名密钥通过服务器私有文件和 systemd 凭据提供。

Jenkins 裁决字段包括 `lemma_id`、`head_sha`、`verdict`、`manifest`、`run_id` 和 `run_attempt`。ACCEPTED 的 manifest 含 rests_on 与 defs，各为包含 module 和 sha256 的数组。REJECTED 使用 null。SQLite 按 run_id 和 run_attempt 去重。

### 杭州 OSS 受信底座发布

`goldbach-ci-proof-base-publish.path` 监听主 CI 的受信快照目录。定时器补跑遗漏的切换和发布失败。发布进程读取 `proof-bases/current` 指向的快照，把 Lean 运行时与证明源码分别打包。合入新证明时可复用运行时包。

发布进程校验两份对象后更新私有前缀 `maintenance/goldbach-main/proof-bases/published/v1/latest.json`。清单记录 Git 版本、目录版本、对象 VersionId、字节数和 SHA-256。弹性节点应按清单中的 VersionId 取件，验证两份归档及关键文件的哈希，再安装到同一只读目录。

主 CI 需要 GNU tar、zstd 和 Python。把 `publish_proof_base.py` 与 `lean_dep_cache.py` 安装到 `/opt/goldbach-ci/oss-publisher/app`，安装三个 systemd 单元，并在 `/etc/goldbach-ci/proof-base-oss.env` 配置 `GOLDBACH_OSS_BUCKET` 和 `GOLDBACH_SIGNER_DESTINATION`。发布连接使用专用 SSH 私钥及签发主机的固定指纹。签发机运行 `proof_base_oss_signer.py`，只接受该私有前缀内的请求，复用由签发机保管的 OSS 授权。首次运行通过后启用 `path` 和 `timer`。

弹性重放为各阶段安排主 CI 对应上限的三倍，并按单次重放剩余时间截短。一个案例的 120 分钟总上限包含内存超限后降核重试和清理。

服务端目录 /opt/goldbach-web，状态目录 /var/lib/goldbach-web。公网入口使用 nginx 的 HTTPS 443 端口。

发布站点时，按上表将应用、页面、静态资源、两个任务清单和地区数据放入 `/opt/goldbach-web/`，再重启 `goldbach-web`。主域名的 `GET /api/catalogue-status` 和 movan.tech 的 `GET /goldbach/api/catalogue-status` 提供供工具使用的冻结命题哈希、验证状态及领取状态。网页使用 /api/overview 获取汇总，打开路线后分页读 /api/task-page，展开单题时读 /api/task。旧 /api/status 请求返回 410。

舰队定期读取全台状态时，运行 `python tools/goldbach.py catalogue-status --problem goldbach`。输出与完整目录接口相同。命令使用 gzip，并在用户缓存目录保存每个研究台的公开清单。自定义客户端可请求 `api/catalogue-status?view=compact`，保存响应中的 `manifest`（按顺序排列的任务 ID、是否为拆题、冻结命题 SHA-256 三元组）及 `manifest_sha256`。下次附带 `&known_manifest=<摘要>`，清单相同时响应省略三元组；不匹配时在同一响应内返回新清单。每次的 `proved` 是当前已验证条目在该清单中的从零起算下标，`desk.assignments` 是当前领取状态。只查看单题时使用 `api/task?lemma=ID`。


社区入口的版式不变：首页研究台右侧栏（`hero_community_card()`）和页脚上方的社区带（`site_dock()`）。三个二维码都不落盘，由 `deploy/qr.py` 按 `server.py` 里的邀请链接编码，并保留各自原图的风格（微信黑色圆角模块与微信图标、QQ 青到紫渐变圆点与环形定位加企鹅、中心组纯黑方块）。页面只内嵌打包后的矩阵（`qr.matrix_payload`，base64，每个码约 190～540 字节），由 `deploy/discussion.js` 在浏览器里画出 SVG，因此正常访问不产生图片请求，也不传图片字节；`/discussion-wechat-qr.svg`、`/discussion-qr.svg` 和 `/core-team-signup.svg` 仍由服务端渲染，作为无 JavaScript 时的回退。宽度尽量让给二维码：侧栏列宽 `clamp(24rem, 33vw, 38rem)`、二维码 `clamp(144px, 11vw, 208px)`，页脚带 `clamp(144px, 11vw, 180px)`，手机上 144 像素。换 QQ 群时用 `zbarimg --raw <图片>` 解出新群的邀请链接，改 `server.py` 的 `QQ_GROUP_URL` 并同步 `qq_discussion_copy` 的群号；换微信群码时更新 `WECHAT_GROUP_URL` 和 `DISCUSSION_EXPIRES`（按微信标注的北京时间有效期填写），到期后页面自动隐藏微信群入口，QQ 群入口保留。编码器只支持字节模式和 H 级纠错，链接长度上限为 119 字节，超出会抛出异常；圆点和较密的符号在 112 像素以下难以识别。`deploy/discussion.js` 里的样式表镜像自 `qr.py`，`python -B -m unittest deploy.test_qr` 会核对两处一致、三个链接的编码结果，并在本机有 `zbarimg` 和 `rsvg-convert` 时做解码回环。

二次型素数研究台的 `/goldbach/problems/quadratic-primes/api/overview` 返回 `lpf_record`。其中 `baseline` 链接外部 1.323 论文及其有限证书，`verified` 是本站权威核验通过的最高指数，暂缺时为 null。登记新的挑战值时，请在 `research/problems.json` 使用新的任务 ID、十进制字符串 `lpf_exponent` 和 `deploy/landau.py` 的 `record_statement` 生成的固定命题。参与者可领取该任务并提交 Lean 证明。通过核验的运行与任务租约及命题哈希匹配后，访客即可在记录上打开对应的 GitHub Check。

多问题目录位于 `/goldbach/problems/`。将 `research/problems.json` 同样部署到 `/opt/goldbach-web`。新问题以 `/goldbach/problems/<slug>/` 为入口，拥有独立的状态接口、加入说明和 SQLite 数据库。哥德巴赫沿用 `gaps.json` 与 `verdicts.sqlite3`。新问题可用 `python tools/goldbach.py claim --problem <slug>` 领取；提交、续租和归还从租约读取问题编号。签名队列为每个问题保留一部分批次位置，空余位置继续处理等待中的任务。签名判定按任务归属路由，新增问题的判定须关联已授权的运行。

目录卡片显示每个问题在权威 Lean 核验下的进度和当前可领取的引理数。复制单条引理的提示词时，命令同时包含问题标识和引理编号。每个子题标记了一条可由多组独立试证的任务，其他任务保持独占领取。

运行 `python -B -m unittest deploy.test_desk_scale -v` 可同时验证并发领取、跨题使用租约被拒绝、重复签名判定不重复计榜，以及现有哥德巴赫流程。

团队凭证由站点管理员使用同目录下的 `issue_fleet_pass.py HANDLE /private/path/pass` 签发，有效七天。控制器以绑定账号运行 gh，将 `GOLDBACH_FLEET_FILE` 指向项目目录外的凭证，每个助手使用独立 checkout。普通账号同时持有一条任务，每个普通来源网络同时最多三条；团队凭证可在同一网络、同一账号下持有 128 条。提交排队时间为 12 小时。签名队列每轮取至多 16 个提交，优先处理从未轮询的记录。可在独立临时数据库中运行 `python -B -m unittest deploy.test_desk_scale -v` 复测。

`/goldbach/join.txt` 和 `/goldbach/join-zh.txt` 对应一键参与提示词。任务台在 `/goldbach/api/desk/` 接受领取、续约、归还和登记提交。租约通过 Authorization 请求头传递。

知乎访客可从 `https://www.goldbach.tech/?lang=zh&from=zhihu#participation` 打开参与引导。现有入口 `https://www.movan.tech/goldbach/?lang=zh&from=zhihu#participation` 使用同一套页面。访客可以直接选题、阅读引理和复制提示词。准备提交证明时，参与者在运行 Agent 的环境用 `gh auth login --hostname github.com --web` 打开 GitHub 授权，验证流程沿用 GitHub PR。

自动领取优先覆盖无人领取的题目，再按每题和每条路线的活跃人数均衡分配。标记 parallel 的难题支持多份独立租约；其他引理独占。某题首次通过后，释放尚未开始核验的同题租约，已在核验的提交仍可接收判定。指定编号领取时只考虑该编号。
PR 作者在登记提交后用 `/goldbach-check <gap>` 触发 Jenkins 正式裁决。Jenkins 使用任务台签名密钥发送授权请求。
授权绑定 PR、提交 SHA、作者和固定命题哈希。结果写入同一 SQLite 数据库，并更新参与动态和贡献榜。

评论事件未直接派发时，`goldbach-ci-desk-poll.timer` 定期核对已登记提交、PR 作者、提交 SHA 和作者命令。用 `journalctl -u goldbach-ci-desk-poll.service` 查看待处理队列，用 `journalctl -u goldbach-ci-desk-outbox.service` 查看裁决回写。

## 一次完整的线上核验

2026-11-26，PR #2738 由 Jenkins 完成正式 Lean 核验。生产任务台记录了 `ACCEPTED`，GitHub App 在同一提交上回写了 `success`。可分别核对任务台裁决与 GitHub Check。[PR #2738](https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/2738) · [正式裁决 Check](https://github.com/CGandGameEngineLearner/goldbach-proofs/runs/139975214046)
