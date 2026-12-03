# 新增弹性节点接入说明

## 准备主机

按仓库首页列出的两个上游 SHA 重建 controller 和 worker 源码树。将 worker 部署在专用 Linux 主机。检查磁盘空间、cgroup v2、可用 CPU 和内存。用 root 在专用节点上运行 `worker/deploy/jenkins/elastic-host-bootstrap.sh`。确认 zram 启用，core dump 已禁用。按当前池内的参考分数做单核和全核测试，未通过准入的节点保持暂停派单。

## 配置连接与凭据

复制仓库根目录的 `example.env` 到部署控制机上，填写实际 OSS 区域、内网 Endpoint、Bucket、签名端 SSH 目标和文件路径。按角色将需要的变量安装到 systemd 的 `/etc/goldbach-elastic/deployment.env` 或远端强制命令的启动环境。SSH 客户端设置的环境不会自动传入远端签名器。各角色的密钥应分别在本机生成，环境文件只保存凭据存储位置。

在控制机的 `GOLDBACH_NODES_SSH_CONFIG` 中为节点添加 SSH 别名，配置如需使用的跳板、独立客户端身份和已从云管理通道核实的主机指纹。启用 StrictHostKeyChecking 和 IdentitiesOnly。节点端为控制面公钥设置强制命令，仅分派 ready、sync、verify 和 return-cache。OSS 签名器载入 `GOLDBACH_OSS_CREDENTIAL_FILE`，只向节点交付所需对象的短时内网授权。

## 建立信任与验收

1. 在节点生成 Ed25519 证书签名密钥，私钥路径由 `GOLDBACH_NODE_SIGNING_KEY` 指定，仅将对应公钥交给主 CI。它与 SSH 登录密钥用途不同。
2. 用既有底座发布服务签发的清单从内网安装 L0。校验归档大小、SHA-256、Lean、Mathlib 锁文件与 CheckLemma。为本地缓存预留空间，按任务闭包在开跑前补齐 L1。
3. 在旁路的 `nodes.json` 中登记受支持别名、实例标识、准入结果和有效期，在 `policy.json` 的 workers 映射中登记同名节点的核验公钥。两个配置分别原子替换，节点从暂停派单开始。本版本调度器支持 worker-1 至 worker-6；扩充槽位需连同调度与监控一起修改。
4. 用控制机的 SSH 配置执行 `ssh -F "$GOLDBACH_NODES_SSH_CONFIG" worker-1 ready`。核对回传实例、L0 和 CPU 数。影子任务应与主 CI 裁决一致；另验一次闭包冲突拒收和原通道回退。
5. 开启该节点准入后查看正式接单计数、缓存同步及源码抽检。退池时先停止派单、等待当前任务完成，再撤销该节点公钥。主 CI 核验进程独立于旁路。

## 验收依据

本次代码来自 AW-000050 第 137 条验收的版本 18e8ad6d。历史实验对应固定回执 [AF-000040-001](https://ai4s.dwknowledge.cloud/artifacts/files/AF-000040-001)。连接参数已改为环境变量，真实节点登记表和凭据留在部署端。
