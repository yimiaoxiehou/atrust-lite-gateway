#!/usr/bin/env bash
# aTrust 隧道健康检查 + 自动重登（宿主侧，跑在 atrust-autologin 容器外）
#
# 依赖：容器 atrust-autologin 在跑，暴露 SOCKS5 127.0.0.1:1081。
# 凭据取自 runtime.env（默认 /etc/atrust-vpn/runtime.env），只拷进容器 /tmp 用完即删，
# 不出现在命令行参数里。
#
# 退出码：
#   0  隧道正常（或已自动恢复）
#   10 需要验证码坐标：验证码图已导出到 $CAPTCHA_OUT，按提示重跑
#   11 需要 TOTP：在 runtime.env 里补 ATRUST_TOTP_KEY
#   12 重登失败
#
# 用法：
#   bash scripts/atrust-relogin.sh            # 检查并按需重登
#   bash scripts/atrust-relogin.sh --check    # 只检查，不重登
#   bash scripts/atrust-relogin.sh --coords "132,78 156,97 78,31"

set -euo pipefail

CONTAINER="${ATRUST_CONTAINER:-atrust-autologin}"
ENV_FILE="${ATRUST_ENV_FILE:-/etc/atrust-vpn/runtime.env}"
SOCKS_HOST="${ATRUST_SOCKS_HOST:-127.0.0.1}"
SOCKS_PORT="${ATRUST_SOCKS_PORT:-1081}"
# 是否要求"客户端确实挂了内网路由"才算健康。默认要求，避免被同机其它代理的
# 连通性骗过去（详见 tunnel_connected 注释）。
TUNNEL_GATE="${ATRUST_TUNNEL_GATE:-1}"
# 隧道健康检查目标（内网任意可达的 host:port）。优先取环境变量，其次 runtime.env。
# 两者都没有时不做 TCP 探测，只做 SOCKS 存活探测——宁可报"未验证"，也不要拿一个
# 编造出来的地址当真实目标（那会稳定产生假阴性的 tunnel-down）。
ENV_HEALTH_TARGET=""
if [[ -z "${ATRUST_HEALTH_TARGET:-}" && -r "${ENV_FILE}" ]]; then
  ENV_HEALTH_TARGET="$(sed -n 's/^[[:space:]]*ATRUST_HEALTH_TARGET[[:space:]]*=[[:space:]]*//p' "${ENV_FILE}" \
    | head -1 | tr -d '\042\047\015')"
fi
HEALTH_TARGET="${ATRUST_HEALTH_TARGET:-${ENV_HEALTH_TARGET}}"
CAPTCHA_OUT="${ATRUST_CAPTCHA_OUT:-/tmp/atrust-captcha-web.png}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGIN_SCRIPT="${SCRIPT_DIR}/atrust-web-login.py"

MODE="relogin"
COORDS=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) MODE="check"; shift ;;
    --coords) COORDS="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,20p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

tunnel_ok() {
  python3 - "$SOCKS_HOST" "$SOCKS_PORT" "$HEALTH_TARGET" <<'PY'
import socket, struct, sys
sh, sp, target = sys.argv[1], int(sys.argv[2]), sys.argv[3]
host, _, port = target.partition(":")
port = int(port or 443)
try:
    s = socket.create_connection((sh, sp), 6)
    s.sendall(b"\x05\x01\x00")
    if s.recv(2) != b"\x05\x00":
        sys.exit(1)
    hb = host.encode()
    s.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack(">H", port))
    r = s.recv(10)
    sys.exit(0 if len(r) >= 2 and r[1] == 0 else 1)
except Exception:
    sys.exit(1)
PY
}

liveness_ok() {
  python3 - "$SOCKS_HOST" "$SOCKS_PORT" <<'PY'
import socket, sys
sh, sp = sys.argv[1], int(sys.argv[2])
try:
    s = socket.create_connection((sh, sp), 6)
    s.settimeout(6)
    s.sendall(b"\x05\x01\x00")
    sys.exit(0 if s.recv(2) == b"\x05\x00" else 1)
except Exception:
    sys.exit(1)
PY
}

tunnel_connected() {
  # 隧道是否真的连上，看客户端有没有把内网路由挂到 utun* 上。
  #
  # 为什么不能只靠"能连到目标"：本机若还有别的代理（Mihomo / sing-box TUN 等）
  # 把同一段内网路由兜着，那么 aTrust 明明没登录，SOCKS 探测照样通，
  # watchdog 会一直以为健康、永远不重登（2026-12-02 实测踩到）。
  # 确需关闭这道闸（例如网关走非 TUN 的代理模式）就设 ATRUST_TUNNEL_GATE=0。
  [[ "${TUNNEL_GATE}" == "1" ]] || return 0
  # 先把输出收进变量再 grep：直接 `docker exec ... | grep -q` 会让 grep 提前退出，
  # docker 收到 SIGPIPE 返回 141，被 pipefail 判成整体失败 —— 隧道明明是通的也报 down。
  local routes
  routes="$(docker exec "$CONTAINER" sh -c \
    'ip route show table 2 2>/dev/null; ip route show 2>/dev/null' 2>/dev/null || true)"
  grep -q 'dev utun' <<< "${routes}"
}

probe_ok() {
  if ! tunnel_connected; then
    return 1
  fi
  if [[ -n "${HEALTH_TARGET}" ]]; then tunnel_ok; else liveness_ok; fi
}

probe_label() {
  if [[ -n "${HEALTH_TARGET}" ]]; then printf 'tunnel + socks %s:%s -> %s' "$SOCKS_HOST" "$SOCKS_PORT" "$HEALTH_TARGET"
  else printf 'tunnel + socks %s:%s（未配置 ATRUST_HEALTH_TARGET，仅存活探测）' "$SOCKS_HOST" "$SOCKS_PORT"; fi
}

if probe_ok; then
  echo "tunnel-ok  ($(probe_label))"
  exit 0
fi

echo "tunnel-down ($(probe_label) 不通)"
if [[ "$MODE" == "check" ]]; then
  exit 1
fi

if ! docker inspect -f '{{.State.Running}}' "$CONTAINER" >/dev/null 2>&1; then
  echo "容器 ${CONTAINER} 不存在" >&2
  exit 12
fi
if [[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER")" != "true" ]]; then
  echo "容器 ${CONTAINER} 未运行，先 docker start ${CONTAINER}" >&2
  exit 12
fi

[[ -r "$ENV_FILE" ]] || { echo "读不到 $ENV_FILE（需要 sudo）" >&2; exit 12; }
[[ -f "$LOGIN_SCRIPT" ]] || { echo "缺少 $LOGIN_SCRIPT" >&2; exit 12; }

TMP_ENV="/tmp/.atrust-relogin-$$.env"
cleanup() {
  docker exec "$CONTAINER" rm -f /tmp/.atrust-relogin.env >/dev/null 2>&1 || true
  rm -f "$TMP_ENV"
}
trap cleanup EXIT

# 只挑需要的键，避免把整个 env 文件搬进容器
grep -E '^(ATRUST_(USERNAME|PASSWORD|TOTP_KEY))=' "$ENV_FILE" > "$TMP_ENV" || true
if ! grep -q '^ATRUST_USERNAME=' "$TMP_ENV"; then
  echo "$ENV_FILE 里没有 ATRUST_USERNAME" >&2
  exit 12
fi

docker cp "$LOGIN_SCRIPT" "$CONTAINER":/tmp/atrust-web-login.py >/dev/null
docker cp "$TMP_ENV" "$CONTAINER":/tmp/.atrust-relogin.env >/dev/null
docker exec "$CONTAINER" chmod 600 /tmp/.atrust-relogin.env >/dev/null 2>&1 || true

ARGS=(python3 /tmp/atrust-web-login.py)
if [[ -n "$COORDS" ]]; then
  ARGS+=(--coords "$COORDS")
fi

set +e
OUT="$(docker exec "$CONTAINER" sh -c 'set -a; . /tmp/.atrust-relogin.env; set +a; exec "$@"' sh "${ARGS[@]}" 2>&1)"
RC=$?
set -e
printf '%s\n' "$OUT"

case "$RC" in
  0)
    docker cp "$CONTAINER":/tmp/atrust-web-captcha.png "$CAPTCHA_OUT" >/dev/null 2>&1 || true
    for _ in 1 2 3 4 5 6; do
      sleep 5
      if probe_ok; then echo "tunnel-restored"; exit 0; fi
    done
    echo "登录返回成功但隧道仍未起，检查客户端日志" >&2
    exit 12
    ;;
  10)
    docker cp "$CONTAINER":/tmp/atrust-web-captcha.png "$CAPTCHA_OUT" >/dev/null 2>&1 || true
    echo "需要验证码坐标：图已导出到 ${CAPTCHA_OUT}"
    echo "读出三个字和坐标后执行：bash $0 --coords \"x1,y1 x2,y2 x3,y3\""
    exit 10
    ;;
  11) echo "需要 TOTP：在 $ENV_FILE 里加 ATRUST_TOTP_KEY=<base32 密钥>" >&2; exit 11 ;;
  *)  echo "重登失败（rc=$RC）" >&2; exit 12 ;;
esac
