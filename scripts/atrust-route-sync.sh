#!/usr/bin/env bash
# atrust-route-sync.sh — 为 aTrust 内网网段建立「免代理」透明路由
#
# 链路：本机进程 -> nat REDIRECT -> gost red 监听(127.0.0.1:8421)
#        -> aTrust Lite Gateway SOCKS5(127.0.0.1:1081) -> 内网 SS 节点 -> 目标
#
# 只处理本机（OUTPUT 链）发起的 TCP。容器（FORWARD 链）不在此脚本范围内。
#
# 用法：
#   sudo bash scripts/atrust-route-sync.sh up       建立规则
#   sudo bash scripts/atrust-route-sync.sh down     拆除规则
#   sudo bash scripts/atrust-route-sync.sh status   查看状态 + 连通性探测
#   sudo bash scripts/atrust-route-sync.sh up --dry-run
#   sudo bash scripts/atrust-route-sync.sh up --strict   gost 未就绪时直接失败
#
# 网段、端口与探测目标可用环境变量覆盖：
#   ATRUST_ROUTE_NETS="172.18.64.0/24 172.18.65.0/24"
#   ATRUST_RED_PORT=8421
#   ATRUST_HEALTH_TARGET=172.18.64.74:5432   （不设则跳过探测）

set -euo pipefail

CHAIN="ATRUST_RED"
RED_PORT="${ATRUST_RED_PORT:-8421}"
NETS="${ATRUST_ROUTE_NETS:-172.18.64.0/24 172.18.65.0/24}"
HEALTH_TARGET="${ATRUST_HEALTH_TARGET:-}"
COMMENT="atrust-lite-gateway"

action="${1:-status}"
shift || true
dry_run=0
strict=0
for arg in "$@"; do
  case "${arg}" in
    --dry-run) dry_run=1 ;;
    --strict) strict=1 ;;
    *) echo "unknown option: ${arg}" >&2; exit 2 ;;
  esac
done

run() {
  if [[ "${dry_run}" == "1" ]]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

need_root() {
  if [[ "$(id -u)" != "0" ]]; then
    echo "需要 root：sudo bash $0 $action" >&2
    exit 1
  fi
}

chain_exists() {
  iptables -t nat -n -L "${CHAIN}" >/dev/null 2>&1
}

ensure_chain() {
  chain_exists || run iptables -t nat -N "${CHAIN}"
}

# OUTPUT 里挂一条跳转（幂等）
ensure_jump() {
  if ! iptables -t nat -C OUTPUT -p tcp -j "${CHAIN}" -m comment --comment "${COMMENT}" 2>/dev/null; then
    run iptables -t nat -A OUTPUT -p tcp -j "${CHAIN}" -m comment --comment "${COMMENT}"
  fi
}

drop_jump() {
  while iptables -t nat -C OUTPUT -p tcp -j "${CHAIN}" -m comment --comment "${COMMENT}" 2>/dev/null; do
    run iptables -t nat -D OUTPUT -p tcp -j "${CHAIN}" -m comment --comment "${COMMENT}"
  done
}

# 端口是否在监听
port_listening() {
  ss -lntH 2>/dev/null | awk '{print $4}' | grep -qE "[:.]${RED_PORT}\$"
}

do_up() {
  need_root

  # fail-closed：即使 gost 还没起来也装规则。
  # 这样内网流量只会被拒绝，而不会经默认网关漏到公网。
  if ! port_listening; then
    echo "警告：gost red 监听 127.0.0.1:${RED_PORT} 未就绪，规则将处于 fail-closed 状态。" >&2
    echo "      启动方式：systemctl --user restart gost.service" >&2
    if [[ "${strict}" == "1" ]]; then
      return 1
    fi
  fi

  ensure_chain
  # 重建内容：先清空，再按固定顺序写入
  run iptables -t nat -F "${CHAIN}"
  # 回环与已重定向的流量直接放行，避免二次处理
  run iptables -t nat -A "${CHAIN}" -d 127.0.0.0/8 -j RETURN
  for net in ${NETS}; do
    run iptables -t nat -A "${CHAIN}" -d "${net}" -p tcp -j REDIRECT --to-ports "${RED_PORT}"
  done
  ensure_jump

  echo "已建立透明路由："
  echo "  网段  : ${NETS}"
  echo "  REDIRECT -> 127.0.0.1:${RED_PORT} (gost red)"
  echo "  链路  : aTrust SOCKS5 127.0.0.1:1081 -> 内网 SS 节点（见 gost.yml）"
}

do_down() {
  need_root
  drop_jump
  if chain_exists; then
    run iptables -t nat -F "${CHAIN}"
    run iptables -t nat -X "${CHAIN}"
  fi
  echo "已拆除透明路由（网段恢复默认路由，不再可达内网）"
}

probe() {
  local hp="$1" host port
  host="${hp%:*}"
  port="${hp##*:}"
  python3 - "${host}" "${port}" <<'PY'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    s = socket.create_connection((host, port), timeout=8)
    s.settimeout(8)
    # PostgreSQL SSLRequest：服务端回 'S' 或 'N' 说明握手到了 PG
    s.sendall((8).to_bytes(4, "big") + (80877103).to_bytes(4, "big"))
    r = s.recv(1)
    s.close()
    print("OK" if r in (b"S", b"N") else f"unexpected:{r!r}")
except Exception as exc:
    print(f"FAIL {exc}")
PY
}

do_status() {
  echo "== gost 服务 =="
  if port_listening; then
    echo "  red 监听 127.0.0.1:${RED_PORT}  : 在听"
  else
    echo "  red 监听 127.0.0.1:${RED_PORT}  : 未监听"
  fi
  ss -lntH 2>/dev/null | awk '$4 ~ /:8899$/ {print "  socks5 监听 :8899             : 在听"}'

  echo
  echo "== nat 规则 =="
  if iptables -t nat -n -L "${CHAIN}" >/dev/null 2>&1; then
    iptables -t nat -L "${CHAIN}" -n -v --line-numbers
    if iptables -t nat -C OUTPUT -p tcp -j "${CHAIN}" -m comment --comment "${COMMENT}" 2>/dev/null; then
      echo "  OUTPUT 跳转 : 已挂载"
    else
      echo "  OUTPUT 跳转 : 未挂载（规则存在但未生效）"
    fi
  else
    echo "  chain ${CHAIN} 不存在（未建立透明路由）"
  fi

  echo
  echo "== 路由表 =="
  for net in ${NETS}; do
    printf '  %-18s -> %s\n' "${net}" "$(ip route get "${net%/*}" 2>/dev/null | head -1)"
  done

  echo
  echo "== 连通性（直连，不经代理参数）=="
  if [[ -n "${HEALTH_TARGET}" ]]; then
    printf '  %-22s %s\n' "${HEALTH_TARGET}" "$(probe "${HEALTH_TARGET}")"
  else
    echo "  未设置 ATRUST_HEALTH_TARGET，跳过探测"
    echo "  例：sudo ATRUST_HEALTH_TARGET=172.18.64.74:5432 bash $0 status"
  fi
}

case "${action}" in
  up) do_up ;;
  down) do_down ;;
  status) do_status ;;
  *) echo "用法: $0 {up|down|status} [--dry-run] [--strict]" >&2; exit 2 ;;
esac
