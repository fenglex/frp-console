# frp-console

frp 的管理面（control plane）：集中管理 frpc 配置，浏览器里改隧道、验证、发布、回滚，
客户端机器上一条命令接入，之后配置改动自动下发、自动重载、自动自愈。数据面仍由原生
frp 承担，frp-console 只是每个客户端机器上的一个 sidecar（frpc + agent）。

```
浏览器 ──HTTP──▶ frp-console（服务端，18000）◀──30s 轮询── agent（每台客户端机器）
                    │ 写 SQLite / 快照                    │ 渲染 config.toml
                    └── frp 发行包分发                     ▶ frpc（admin API: reload/verify/status）
 frpc ──长连接──▶ frps（原样使用，零改动）
```

核心语义：**控制台上的一切编辑都不会直接生效**——生效的唯一途径是 agent 在 ≤30s 内
拉到新的 desired 配置并 `frpc verify → reload`（冷段变更则重启 frpc）。因此不存在
「改了但忘了下发」的状态；回滚就是「把旧快照重新发布一遍」。

## 功能

- **frps 实例管理**：地址 / bindPort / token，doctor 做 TCP 可达性检查；同 frps 内
  remotePort 唯一性在数据库层强制。
- **客户端管理**：名称、分组、frp 版本、admin 端口/账号密码；拉取 token 只存哈希；
  一键接入脚本（curl | bash）装好 frpc + agent + systemd 单元，幂等可重装。
- **隧道管理**：tcp/udp/http/https/stcp/sudp/xtcp/tcpmux 代理与 stcp/sudp/xtcp
  visitor；白名单内的扩展字段（transport.*、healthCheck.*、loadBalancer.*、
  metadatas.*、plugin 对象）原样透传。
- **发布/回滚**：每次发布先 `frpc verify --strict-config`，通过才生成快照并标记
  desired；重复发布同一内容直接拒绝；回滚选择任意历史快照，恢复隧道定义并发布新 rev。
- **状态机**：`ok / pending / drift / failed / offline`。agent 每个周期上报
  applied 哈希 + frpc /api/status；applied ≠ desired、代理未 running、frpc 进程不在、
  上报出错分别落 drift / failed；配置文件被外部篡改会被 agent 自动恢复（审计留痕）；
  超过 `FRP_CONSOLE_OFFLINE_AFTER`（秒，默认 90）无上报判 offline。
- **审计**：所有变更（who/when/before/after/快照号）入库，UI 可查。
- **用户与角色**：admin / operator / viewer；viewer 只读；scrypt 密码哈希；会话
  cookie + per-session CSRF；登录失败锁定；首次登录强制改密。
- **frp 发行包**：从 GitHub Release 下载（校验 sha256）或离线 `frp import`；客户端
  安装时按 os/arch/version 从服务端下载对应二进制。

## 服务端一键部署

要求：Linux x86_64、systemd、Python ≥3.11、root。

```bash
bash src/frp_console/deploy/install-server.sh \
    --url http://<服务器IP或域名>:18000          # 客户端可达的地址（接入命令里会用到）
    # 可选：--port 18000  --data-dir /var/lib/frp-console  --no-fetch-frp
```

脚本做完全部事情：建 `/opt/frp-console/venv` 并安装本包 → 初始化数据库并创建 admin
（打印一次性初始密码，同时存到 `/opt/frp-console/initial_admin_password.txt`，登录
改密后删除）→ 装 systemd 服务 `frp-console` 并启动 → `/healthz` 健康检查 → 预取
frp 发行包（无外网时仅告警，之后可离线导入）。幂等：重复执行即升级，不动数据库。

运维：

```bash
systemctl {status,restart} frp-console
# CLI 管理命令需要先带上服务端的环境文件（数据目录等）：
set -a; . /opt/frp-console/console.env; set +a
frp-console frp list / frp fetch / frp import <tar.gz> / doctor
```

## 客户端一键接入

1. 面板「客户端」→ 新建（选 frps、版本、admin 端口）→ 页面给出一条命令；
2. 到目标机器（root）执行，例如：

```bash
curl -fsSL http://console.example.com:18000/install.sh | bash -s -- \
    --console http://console.example.com:18000 --token <客户端token>
```

安装内容：`/usr/local/lib/frp-console/<name>/frpc`（按需从服务端下载）、
`/etc/frp-console/<name>.creds`（0600）、systemd 单元 `frpc-<name>.service` +
`frp-console-agent-<name>.{service,timer}`（30s 周期）。幂等，重复执行即更新。
SELinux Enforcing 的机器上，如果 frpc 连接 frps 的端口被拒
（`dial tcp ...: permission denied`），要么给端口打标
（`semanage port -a -t <svc>_port_t -p tcp <port>`），要么临时 `setenforce 0` 验证。

## frps 从哪来？

frp-console 不部署 frps——frps 按原有方式自行安装运行（ systemd / 裸进程 / k8s 均可）。
面板「frps 实例」页把已有 frps 的地址与 token 登记进来即可；一个 frp-console 可管多个
frps，一个 frps 也可被多个 frp-console 分管不同的客户端（token 相同即可）。

## CLI 速查

```
frp-console init [--yes]                       # 初始化（建库、建管理员）
frp-console serve [--host] [--port]            # 前台运行（systemd 用的是它）
frp-console frps add <name> <addr> --port N --token T
frp-console client add <name> --frps local --version 0.72.1 [--print-token]
frp-console tunnel add <client> ssh --type tcp --local-port 22 --remote-port 16022
frp-console push <client> [--note ...]         # 手动发布（平时 agent 自动同步，可不 push）
frp-console verify <client>                    # 立即用 frpc verify 校验 desired
frp-console status [client]                    # 状态总览
frp-console history <client>                   # 发布/回滚/上报历史
frp-console rollback <client> --snapshot N     # 回滚到快照
frp-console frp fetch|import|list              # frp 发行包管理
frp-console user create|list|reset-password|set-role|disable
frp-console agent print|enable|disable         # 客户端 agent 的 systemd 单元
frp-console doctor                             # 环境自检（目录/权限/frps可达/frp包）
frp-console audit                              # 审计日志
```

## Agent API（供脚本对接）

全部挂在 `/api/v1/agent/*`，`Authorization: Bearer <拉取token>`（token 即身份，
只对应一个客户端）：

| 端点 | 说明 |
|---|---|
| `GET /info` | env 格式的 bootstrap 事实（名称/版本/admin 凭据） |
| `GET /desired` | 当前期望配置文本；`ETag`/`If-None-Match` 协商，未变返回 304；头里带 `X-Frp-Restart`（冷段变更需重启 frpc） |
| `GET /frp/{os_arch}/{version}` | 下载对应 frp 发行包 |
| `POST /report` | 上报：`X-Applied-Hash`、`X-Verify-Ok`、`X-Reload-Ok`、`X-Frpc-Running`、`X-Error-B64`…；body 为 frpc `/api/status` 原文 |

## 数据与目录

- SQLite（WAL）：`<data>/console.db`——单进程设计，写串行化；每分钟自动备份到
  `<data>/backups/console-YYYYMMDD-HHMM.db`，保留 14 天。
- 快照：DB 为准，同时落 `<data>/snaps/<client>/<id>.toml`（0600）。
- frp 发行包：`<data>/bin/frp_<ver>_<os>_<arch>/` + `manifest.json`（sha256）。
- 环境变量见 `src/frp_console/settings.py`（`FRP_CONSOLE_DATA_DIR`、`FRP_CONSOLE_URL`、
  `FRP_CONSOLE_OFFLINE_AFTER`、`FRP_CONSOLE_SECURE_COOKIE`、`FRP_CONSOLE_GITHUB_MIRROR`…）。

## 开发与测试

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest tests/        # 38 个单测：渲染/发布/回滚/状态机/agent API/Web/角色
```

设计文档：`frp-console-design.md`（含与实现的对应关系）。
