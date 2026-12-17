#!/usr/bin/env bash
# =============================================================================
# frp-console 服务端一键安装（在控制台服务器上以 root 执行）
#
#   bash deploy/install-server.sh [--src /path/to/frp] [--port 18000] [--url http://1.2.3.4:18000]
#                                 [--data-dir /var/lib/frp-console] [--no-fetch-frp]
#                                 [--frps-addr 1.2.3.4] [--frps-port 7000] [--frps-token TOKEN]
#                                 [--frps-version 0.72.1]
#
#   --url / --frps-addr 省略时：首次安装自动取公网出口 IP（查不到退回本机网卡地址）。
#
# 步骤：检查依赖 → 建 venv 并安装本包 → 写环境文件 → 初始化数据库（建管理员，
# 打印一次性初始密码）→ 装 systemd 服务并启动 → 健康检查 → （可选）预取 frp 发行包。
# 幂等：重复执行只做升级，不覆盖已有数据库与密钥；console.env 已存在时未传的参数沿用旧值。
# =============================================================================
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"   # 仓库根（脚本在 src/frp_console/deploy/）
INSTALL_DIR=/opt/frp-console
ENV_FILE="$INSTALL_DIR/console.env"
FETCH_FRP=1
# 未显式传入的参数：已有 console.env 时沿用其中的值（升级重跑不会把改过的配置打回默认），
# 否则用内置默认值。变量先置空，解析完参数再回填。
PORT=""; HOST=""; PUBLIC_URL=""; DATA_DIR=""; FRPS_ADDR=""; FRPS_PORT=""; FRPS_TOKEN=""; FRP_VERSION=""; FRPS_VERSION=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --src) SRC_DIR="${2:?}"; shift 2 ;;
    --port) PORT="${2:?}"; shift 2 ;;
    --host) HOST="${2:?}"; shift 2 ;;
    --url) PUBLIC_URL="${2:?}"; shift 2 ;;
    --data-dir) DATA_DIR="${2:?}"; shift 2 ;;
    --frp-version) FRP_VERSION="${2:?}"; FRPS_VERSION="${2:?}"; shift 2 ;;
    --frps-addr) FRPS_ADDR="${2:?}"; shift 2 ;;
    --frps-port) FRPS_PORT="${2:?}"; shift 2 ;;
    --frps-token) FRPS_TOKEN="${2:?}"; shift 2 ;;
    --frps-version) FRPS_VERSION="${2:?}"; shift 2 ;;
    --no-fetch-frp) FETCH_FRP=0; shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 1 ;;
  esac
done

die() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "==> $*"; }

[[ $EUID -eq 0 ]] || die "请以 root 运行"
command -v systemctl >/dev/null || die "需要 systemd"
command -v python3 >/dev/null || die "缺少 python3"
# 选一个 >= 3.11 的解释器：优先 python3.12 / python3.11（如 CentOS 9 默认 python3 是 3.9）
PY=""
for cand in python3.13 python3.12 python3.11 python3; do
  command -v "$cand" >/dev/null || continue
  if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PY="$cand"; break
  fi
done
[[ -n "$PY" ]] || die "需要 Python >= 3.11（可先安装：dnf install python3.12 或 apt install python3.11）"
log "使用解释器 $PY ($($PY -V 2>&1))"
[[ -f "$SRC_DIR/pyproject.toml" ]] || die "源码目录不对：$SRC_DIR 下没有 pyproject.toml"

detect_ip() {
  # 第一个非虚拟网卡上的全局 IPv4（跳过 docker*/br-*/veth*/tailscale*/cni*/flannel* 等）
  ip -4 -o addr show scope global 2>/dev/null \
    | awk '$2 !~ /^(docker|br-|veth|tailscale|cni|flannel|virbr|tun|zt|wg)/ && $3=="inet" {split($4,a,"/"); print a[1]; exit}' || true
}

detect_public_ip() {
  # 公网出口 IP（有 curl 时问外部服务，查不到退回本机地址）
  local ip=""
  if command -v curl >/dev/null; then
    for u in http://ip.sb http://ifconfig.me/ip https://myip.ipip.net; do
      ip="$(curl -s -m 4 "$u" 2>/dev/null | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | head -1 || true)"
      [[ -n "$ip" ]] && break
    done
  fi
  printf '%s' "${ip:-$(detect_ip)}"
}

# 回填顺序：1) 命令行参数  2) 已有 console.env  3) 内置默认值
envf() { if [[ -f "$ENV_FILE" ]]; then sed -n "s/^$1=//p" "$ENV_FILE" | head -1; fi; }
for pair in PORT:FRP_CONSOLE_LISTEN_PORT HOST:FRP_CONSOLE_LISTEN_HOST PUBLIC_URL:FRP_CONSOLE_URL \
            DATA_DIR:FRP_CONSOLE_DATA_DIR FRPS_ADDR:FRP_CONSOLE_FRPS_ADDR FRPS_PORT:FRP_CONSOLE_FRPS_PORT \
            FRPS_TOKEN:FRP_CONSOLE_FRPS_TOKEN FRPS_VERSION:FRP_CONSOLE_FRPS_VERSION; do
  var="${pair%%:*}"
  if [[ -z "${!var}" ]]; then printf -v "$var" '%s' "$(envf "${pair#*:}")"; fi
done
PORT="${PORT:-18000}"; HOST="${HOST:-0.0.0.0}"; DATA_DIR="${DATA_DIR:-/var/lib/frp-console}"; FRPS_PORT="${FRPS_PORT:-7000}"
FRP_VERSION="${FRP_VERSION:-${FRPS_VERSION:-0.72.1}}"; FRPS_VERSION="${FRPS_VERSION:-$FRP_VERSION}"
# 首次安装且未指定 --frps-addr：frps 行的 addr 默认是 127.0.0.1，客户端配置会连不上，
# 所以用公网出口 IP 兜底（升级重跑时上面已沿用 console.env 的旧值，不会走到这里）
if [[ -z "$FRPS_ADDR" && ! -f "$ENV_FILE" ]]; then FRPS_ADDR="$(detect_public_ip)"; fi


log "安装目录 $INSTALL_DIR，数据目录 $DATA_DIR，监听 $HOST:$PORT"
mkdir -p "$INSTALL_DIR" "$DATA_DIR"
chmod 700 "$DATA_DIR" || true

log "创建 venv 并安装 frp-console（需要能访问 PyPI）"
if [[ ! -x "$INSTALL_DIR/venv/bin/python" ]]; then
  "$PY" -m venv "$INSTALL_DIR/venv"
fi
"$INSTALL_DIR/venv/bin/pip" install --upgrade pip wheel --quiet
"$INSTALL_DIR/venv/bin/pip" install "$SRC_DIR" --quiet
CLI="$INSTALL_DIR/venv/bin/frp-console"

log "写环境文件 $ENV_FILE"
# 首次安装：URL 与 frps 地址都默认公网出口 IP（客户端在别的网络里也要能连上）
if [[ -z "$PUBLIC_URL" ]]; then PUBLIC_URL="http://$FRPS_ADDR:$PORT"; fi
umask 077
cat > "$INSTALL_DIR/console.env" <<EOF
FRP_CONSOLE_DATA_DIR=$DATA_DIR
FRP_CONSOLE_URL=$PUBLIC_URL
FRP_CONSOLE_LISTEN_HOST=$HOST
FRP_CONSOLE_LISTEN_PORT=$PORT
FRP_CONSOLE_SESSION_IDLE_MINUTES=30
FRP_CONSOLE_OFFLINE_AFTER=90
FRP_CONSOLE_FRPS_ADDR=$FRPS_ADDR
FRP_CONSOLE_FRPS_PORT=$FRPS_PORT
FRP_CONSOLE_FRPS_TOKEN=$FRPS_TOKEN
FRP_CONSOLE_FRPS_VERSION=$FRPS_VERSION
# 单 frps 部署：FRP_CONSOLE_FRPS_ADDR 为控制台生成的客户端配置里的 frps 地址
# （公网可达 IP/域名）；FRP_CONSOLE_FRPS_TOKEN 必须与 frps.toml 的 auth.token 一致
EOF
chmod 600 "$INSTALL_DIR/console.env"

log "初始化数据库（已存在则只补缺；首次启动默认账号 admin/admin）"
set +e; "$CLI" init --yes 2>&1

log "写 systemd 服务"
cat > /etc/systemd/system/frp-console.service <<EOF
[Unit]
Description=frp-console control plane
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=$INSTALL_DIR/console.env
ExecStart=$CLI serve
Restart=always
RestartSec=3
User=root
WorkingDirectory=$DATA_DIR
# 加固项（按需打开）：对 agent API 没有额外依赖，控制台只读写自己的数据目录
# NoNewPrivileges=true
# ProtectSystem=full
# ReadWritePaths=$DATA_DIR $INSTALL_DIR

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --quiet frp-console.service
systemctl restart frp-console.service

log "健康检查"
ok=0
for i in $(seq 1 20); do
  if curl -fsS -m 3 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
[[ $ok -eq 1 ]] || { journalctl -u frp-console -n 30 --no-pager || true; die "服务未能在 20s 内就绪"; }
echo "    /healthz OK"

if [[ $FETCH_FRP -eq 1 ]]; then
  log "预取 frp 发行包 $FRP_VERSION（失败不影响控制台运行，之后可手动 frp fetch）"
  set +e
  env $(grep -o 'FRP_CONSOLE_[A-Z_]*=[^ ]*' "$INSTALL_DIR/console.env" | tr '\n' ' ') \
    "$CLI" frp fetch "$FRP_VERSION" || echo "    WARN: frp fetch 失败（无外网？）。控制台内新建客户端前需先 frp fetch。"
  set -e
fi

cat <<EOF

==============================================================================
 frp-console 已启动
  地址：     $PUBLIC_URL  （面板：$PUBLIC_URL/ ）
  管理端口： $PORT（healthz: /healthz，agent API: /api/v1/agent/*）
  管理员：   admin / admin（首次登录后请立即修改密码）
  数据目录： $DATA_DIR（SQLite + 快照 + frp 发行包缓存）
  服务管理： systemctl {status,restart} frp-console
------------------------------------------------------------------------------
 下一步：
   1. 浏览器打开 $PUBLIC_URL 登录并修改初始密码
   2. 确认 $INSTALL_DIR/console.env 中 FRP_CONSOLE_FRPS_*（地址/端口/token/版本）正确
   3. 新建客户端 → 复制一键接入命令，到目标机器执行即可
==============================================================================
EOF
