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

- **单个 frps**：控制台只对接一个 frps 服务端，地址 / bindPort / token / 版本通过
  `FRP_CONSOLE_FRPS_*` 环境变量配置（首次启动写入数据库）；doctor 做 TCP 可达性检查；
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
  上报出错分别落 drift / failed；配置文件被外部篡改会被 agent 自动恢复（下次
  上报比对 desired 哈希即可发现）；超过 `FRP_CONSOLE_OFFLINE_AFTER`（秒，默认 90）
  无上报判 offline。
- **单账号**：只有一个 admin 账号，不开放注册/多用户。首次安装生成**随机初始密码**
  （安装脚本结尾打印一次，忘记可用 `frp-console passwd` 重置），首次登录强制改密；
  scrypt（N=2^16）密码哈希；会话 cookie + per-session CSRF；改密需验旧密码并吊销其他会话；
  登录失败按**来源 IP** 限速（10 分钟 5 次 → 429），账号本身永不锁死。
- **传输安全**：控制台可直接以 HTTPS 运行（`--tls-cert/--tls-key` 或 `FRP_CONSOLE_TLS_*`），
  此时 Cookie 自动加 `Secure`、下发 HSTS、客户端安装命令自动切到 `https://`（控制台
  一旦启用 TLS 就拒绝生成 `http://` 接入命令，避免 token 明文过网）；`/ca.crt` 暴露服务端
  证书供客户端 `curl --ca` 校验自签证书。响应带 CSP（无内联脚本）、`X-Frame-Options: DENY`、
  `nosniff`、`Referrer-Policy: same-origin`，页面 `Cache-Control: no-store`。
- **JSON API 防跨站**：浏览器 cookie 会话发起的 `/api` 写操作要求同源（校验
  `Sec-Fetch-Site`/`Origin`），同机不同端口上的其他站点无法借管理员会话触发下发/回滚；
  API Key 调用不受影响。
- **API Key**：在「设置」页创建/删除长期密钥，脚本与大模型工具凭 Key 直接调用
  `/api/v1/*`（`Authorization: Bearer fpc_…` 或 `X-API-Key: fpc_…`）；Key 只存哈希、
  只在创建时显示一次；只能访问 JSON API，不能打开页面（不能绕过 CSRF）。
- **版本与回滚**：每客户端固定保留最近 `FRP_CONSOLE_SNAPSHOT_KEEP`（默认 10）个
  配置快照，可在 UI/CLI 里回滚到任意保留版本；客户端列表展示 frpc 版本，frps 版本
  显示在页面页脚，心跳时间显示完整日期+时分秒。
- **frp 发行包**：从 GitHub Release 下载（校验 sha256）或离线 `frp import`；客户端
  安装时按 os/arch/version 从服务端下载对应二进制。

## 服务端一键部署

> 更完整的部署步骤（frps、反向代理 HTTPS、备份升级、故障排查等）见 [DEPLOY.md](DEPLOY.md)。

要求：Linux x86_64、systemd、Python ≥3.11、root。

```bash
bash src/frp_console/deploy/install-server.sh \
    --frps-addr <FRPS_IP> --frps-port 7000 \
    --frps-token '<FRPS_TOKEN>' --frps-version 0.72.1
# 可选：--url http://<服务器IP或域名>:18000 --host 127.0.0.1 --port 18000
#      --data-dir /var/lib/frp-console --no-fetch-frp
#      --tls-cert /path/cert.pem --tls-key /path/key.pem   # 控制台直接跑 HTTPS（推荐公网部署）
```

`--url` 与 `--frps-addr` 可省略：首次安装自动取本机**公网出口 IP**（依次询问 ip.sb / ifconfig.me /
myip.ipip.net，查不到退回本机网卡地址）。**重复执行即升级**：未传的参数沿用已有
`console.env` 里的值，不会把改过的配置打回默认。

脚本做完全部事情：建 `/opt/frp-console/venv` 并安装本包 → 初始化数据库（首次启动
首次自动创建唯一管理员 admin，**初始密码随机生成并在脚本结尾打印一次**，
首次登录强制改密）→ 装 systemd 服务 `frp-console`
并启动 → `/healthz` 健康检查 → 预取 frp 发行包（无外网时仅告警，之后可离线导入）。
幂等：重复执行即升级，自动迁移旧库（v1→v2 会删除审计表、只保留 admin 账号并把其
密码重置为 admin、标记首次登录强制改密；v3→v4 只是给 frps 记录补 `public_addr` / vhost
端口三列，不动数据）。

运维：

```bash
systemctl {status,restart} frp-console
# CLI 管理命令需要先带上服务端的环境文件（数据目录等）：
set -a; . /opt/frp-console/console.env; set +a
frp-console frp list / frp fetch / frp import <tar.gz> / doctor
```

## 客户端一键接入

1. 面板「客户端」→ 新建（选版本、admin 端口）→ 页面给出一条命令；
2. 到目标机器（root）执行，例如：

```bash
curl -fsSL https://console.example.com:18000/install.sh | bash -s -- \
    --console https://console.example.com:18000 --token <客户端token
# 服务端用自签/私有 CA 证书时追加：--ca /path/to/ca.crt   （证书可在控制台 /ca.crt 下载）
```

客户端 token 只在「新建客户端」成功页 / 重置 token 后的页面显示**一次**（不进 URL、不进
访问日志与浏览器历史）；忘了就重置 token。安装脚本把控制台返回的 bootstrap 严格按
`KEY=VALUE` 白名单解析（含引号/`$`/`;` 等字符直接拒绝），frp 包 sha256 缺失即拒装。

安装内容：`/usr/local/lib/frp-console/<name>/frpc`（按需从服务端下载）、
`/etc/frp-console/<name>.creds`（0600）、systemd 单元 `frpc-<name>.service` +
`frp-console-agent-<name>.{service,timer}`（30s 周期）。幂等，重复执行即更新。
SELinux Enforcing 的机器上，如果 frpc 连接 frps 的端口被拒
（`dial tcp ...: permission denied`），要么给端口打标
（`semanage port -a -t <svc>_port_t -p tcp <port>`），要么临时 `setenforce 0` 验证。

## frps 从哪来？

frp-console 不部署 frps——frps 按原有方式自行安装运行（ systemd / 裸进程 / k8s 均可）。
一个 frp-console 对接一个 frps，在控制台的 `console.env` 里配置：

```
FRP_CONSOLE_FRPS_ADDR=1.2.3.4        # 客户端可访问的 frps 地址
FRP_CONSOLE_FRPS_PORT=7000           # frps bindPort
FRP_CONSOLE_FRPS_TOKEN=xxxx          # 必须与 frps.toml 的 auth.token 一致
FRP_CONSOLE_FRPS_VERSION=0.72.1      # 显示在页脚
```

`install-server.sh` 对应参数：`--frps-addr --frps-port --frps-token --frps-version`；
`frp-console frps show|set` 可查看/修改（环境变量非空时以环境变量为准）。

**隧道远端地址**（客户端详情页隧道表里的「远端地址」列，一键复制，JSON API `GET /tunnels`
的 `endpoint` 字段）是站在「使用方」角度的完整地址：tcp/udp → `<frps 主机>:<remotePort>`，
http/https → `http(s)://<首个自定义域名>[:vhost 端口]`，tcpmux → 首个域名，visitor → 本地

「远端地址」用的服务端公网地址可在「设置 → 服务端」页配置（IP 或域名，也可用
`FRP_CONSOLE_PUBLIC_ADDR` 预置），未配置时依次：frps 公网地址 → frps 内网地址 → 自动探测
公网出口 IP（仅经 https 服务查询）。
`<bindAddr>:<bindPort>`；stcp/sudp/xtcp 代理本身没有可连地址（需要 visitor），显示为空。
其中 frps 主机按顺序取：`frp-console frps set --public-addr` 指定的公网地址 → frps 地址本身
是公网 IP/域名 → 控制台 URL 的主机是公网 → 本机公网出口 IP（自动探测，缓存 10 分钟）。
frps 绑在内网/回环地址而客户端从外面连的场景，建议显式设置：

```bash
frp-console frps set --public-addr <公网IP或域名> [--vhost-http-port 8080 --vhost-https-port 8443]
```

## CLI 速查

```
frp-console init [--yes]                       # 初始化（建库、建管理员）
frp-console serve [--host] [--port]            # 前台运行（systemd 用的是它）
frp-console frps show|set [--addr A] [--port N] [--token T] [--version V]
                         [--public-addr H] [--vhost-http-port P] [--vhost-https-port P]
frp-console client add <name> --version 0.72.1 [--frps local] [--print-token]
frp-console client show <client>               # 含每条隧道的远端地址
frp-console import <client> tunnels.json        # 整组替换隧道定义并下发（字段同 tunnel add）
frp-console tunnel add <client> ssh --type tcp --local-port 22 --remote-port 16022
frp-console push <client> [--note ...]         # 手动发布（平时 agent 自动同步，可不 push）
frp-console verify <client>                    # 立即用 frpc verify 校验 desired
frp-console status [client]                    # 状态总览
frp-console history <client>                   # 发布/回滚/上报历史
frp-console rollback <client> --snapshot N     # 回滚到快照
frp-console frp fetch|import|list              # frp 发行包管理
frp-console agent print|enable|disable         # 客户端 agent 的 systemd 单元
frp-console doctor                             # 环境自检（目录/权限/frps可达/frp包）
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

## JSON API（供脚本 / 大模型调用）

控制台的 JSON API 挂在 `/api/v1/*`，两种鉴权方式任选：浏览器会话 cookie（页面内的 fetch
使用；写操作要求同源，跨站/同站不同端口的页面会被 403 `cross_origin`），或
**API Key**（在「设置」页创建，只显示一次，请立即保存；脚本调用请用它）：

```bash
curl -H "Authorization: Bearer fpc_xxxxxxxx" http://console:18000/api/v1/whoami
curl -H "X-API-Key: fpc_xxxxxxxx" http://console:18000/api/v1/clients
```

| 端点 | 说明 |
|---|---|
| `GET /whoami` | 校验 Key 是否有效，返回当前身份 |
| `GET /clients` | 客户端列表（含状态、隧道数） |
| `POST /clients` | 新建客户端；响应里的 `token` 只出现这一次 |
| `POST /clients/{id}/token` | 重置客户端拉取 token（旧 token 立即失效） |
| `POST /clients/{id}/push?note=` | 渲染 → `frpc verify` → 快照 → 标记 desired |
| `POST /clients/{id}/rollback?snapshot=&note=` | 回滚到指定快照并发新 rev |
| `GET /clients/{id}/render` | 预览将要下发的配置文本（不落盘） |
| `GET /tunnels?client_id=` | 隧道列表（`endpoint` = 可直接使用的远端地址，可能为空串） |
| `POST /tunnels` / `PUT /tunnels/{id}` / `DELETE /tunnels/{id}` | 隧道增改删（改完需 push 才生效） |
| `POST /tunnels/{id}/enabled?value=true|false` | 启用 / 停用 |
| `GET /snapshots` / `GET /snapshots/{id}` | 快照列表 / 详情（含配置文本） |
| `GET /metrics` | 客户端状态计数 |

错误统一为 `{"detail": {"code", "message", "detail"}}`；Key 无效或已删除返回 **401**（不是 302）。
典型工作流：`GET /clients` 拿 id → `POST /tunnels` → `POST /clients/{id}/push` → 轮询
`GET /clients` 看 `state` 是否回到 `ok`。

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
.venv/bin/pytest tests/        # 38 个单测：渲染/发布/回滚/状态机/agent API/Web
```

设计文档：`frp-console-design.md`（含与实现的对应关系）。
