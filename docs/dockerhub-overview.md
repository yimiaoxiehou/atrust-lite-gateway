# aTrust Lite Gateway

深信服 aTrust 的 **SDK-only 瘦运行时**。用 Rust supervisor 包住 aTrust PC SDK 的登录流程，
按需拉起 Core / Xtunnel，**只在隧道真正连上之后**才开放内置 SOCKS5 入口。没有托盘 UI、
没有 Electron 前端、没有浏览器。

镜像基于 `scratch`，只包含裁剪过的 runtime root + supervisor，约 400 MB（压缩 107 MB）。

- 源码 / 文档：<https://github.com/yimiaoxiehou/atrust-lite-gateway>
- 金蝶专用版说明：<https://github.com/yimiaoxiehou/atrust-lite-gateway/blob/main/docs/kingdee.md>
- 图形验证码协议：<https://github.com/yimiaoxiehou/atrust-lite-gateway/blob/main/docs/atrust-captcha-interface.md>

> ⚠️ 镜像内含**深信服 aTrust 的专有二进制**。源码仓库不分发这些文件，镜像只是把本地官方
> `.deb` 的裁剪结果打了进去——拉取和使用即表示你已获得深信服的相应授权。

## 镜像信息

| 项 | 值 |
| --- | --- |
| Tag | `2.5.16.20`、`latest` |
| 平台 | `linux/amd64` |
| 压缩 / 解压体积 | 约 107 MB / 400 MB |
| 基础镜像 | `scratch` |
| 上游包 | aTrust `2.5.16.20`（linux/ubuntu/amd64） |
| 不做的事 | 不跑 GUI、不起 Chromium、不含 python |

```bash
docker pull yimiaoxiehou/atrust-lite-gateway:2.5.16.20
```

## 快速开始

### 1. 准备运行时配置

```bash
sudo install -d -m 0700 /etc/atrust-vpn
sudo tee /etc/atrust-vpn/runtime.env >/dev/null <<'EOF'
ATRUST_SERVER=https://atrust.example.com
ATRUST_USERNAME=user@example.com
ATRUST_PASSWORD=change-me
# helper API 的 Bearer token，随机生成：
#   head -c 32 /dev/urandom | base64
ATRUST_HELPER_TOKEN=change-me
EOF
sudo chmod 0600 /etc/atrust-vpn/runtime.env
```

### 2. 启动

```bash
docker run -d --name atrust-lite --restart unless-stopped \
  --device /dev/net/tun --cap-add NET_ADMIN \
  --env-file /etc/atrust-vpn/runtime.env \
  -p 127.0.0.1:54680:54680 \
  -p 1080:1080 \
  yimiaoxiehou/atrust-lite-gateway:2.5.16.20
```

`--device /dev/net/tun` 和 `--cap-add NET_ADMIN` 是硬要求，隧道设备建不出来就登录不了。

### 3. 登录

```bash
TOKEN=$(awk -F= '/^ATRUST_HELPER_TOKEN=/{print $2}' /etc/atrust-vpn/runtime.env)

# 看状态
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:54680/status

# 触发登录（密码来自 env）
curl -fsS -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:54680/connect

# 需要短信 / 动态口令时
curl -fsS -X POST -H "Authorization: Bearer $TOKEN" -d '{"smsCode":"123456"}' \
  http://127.0.0.1:54680/submit-sms
curl -fsS -X POST -H "Authorization: Bearer $TOKEN" -d '{"totp":"123456"}' \
  http://127.0.0.1:54680/submit-totp

# 只做诊断：报告服务端要求的二次认证方式
curl -fsS -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:54680/auth-start
```

### 4. 用隧道

连上后 SOCKS5 才可用：

```bash
curl -x socks5h://127.0.0.1:1080 http://10.0.0.10:5432
psql "host=10.0.0.10 port=5432 dbname=x user=y password=z" --hostaddr=... # 或直接把 SOCKS 给客户端
```

没连上时 1080 端口是**关闭**的（fail-closed），连上才会 listen。

## Supervisor 子命令

镜像的默认命令就是 `run`。要直接调二进制：

```bash
docker run --rm --entrypoint /opt/atrust-lite/atrust-lite-supervisor \
  yimiaoxiehou/atrust-lite-gateway:2.5.16.20 status
```

| 命令 | 作用 |
| --- | --- |
| `run` / `serve` | 常驻，起 helper API + SOCKS |
| `status` | 打印一次 status JSON 后退出 |
| `connect` | 触发一次连接后退出 |
| `disconnect` | 断开后退出 |

## 常用环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ATRUST_SERVER` | — | 门户地址，必填 |
| `ATRUST_USERNAME` / `ATRUST_PASSWORD` | — | 凭据 |
| `ATRUST_HELPER_TOKEN` | — | helper API Bearer token，必填 |
| `ATRUST_HELPER_BIND` / `ATRUST_HELPER_PORT` | `0.0.0.0` / `54680` | helper API 监听 |
| `ATRUST_SOCKS_BIND` / `ATRUST_SOCKS_PORT` | `0.0.0.0` / `1080` | SOCKS5 监听 |
| `ATRUST_SOCKS_MAX_CLIENTS` | `256` | 并发上限，`0` 为不限 |
| `ATRUST_SOCKS_FALLBACK_DOMAINS` | 空 | 允许走 DNS 兜底的域名白名单 |
| `ATRUST_KEEPALIVE_URLS` | 空 | 隧道内 HTTP 探测，保活 |
| `ATRUST_KEEPALIVE_INTERVAL_SECONDS` | `0` | `0` 表示不启用 |
| `ATRUST_HEALTH_FAILURE_THRESHOLD` | 见源码 | 连续失败多少次判死 |

## 限制

- **强制图形验证码的租户用不了纯 SDK 登录**。aTrust PC SDK 的 27 个导出函数里没有任何
  验证码入口，服务端会一直回 `75500000`。这种情况需要先用带浏览器的
  `kenvix/docker-atrust-autologin` 过一次性点选验证码、拿到 `tid`/`tid.sig` 可信设备凭据，
  再让本镜像复用会话。
- 只有 `linux/amd64`。
- 镜像内没有 shell 工具（`/bin/sh` 在，但没有 `ls`/`cat`），排障请用 `docker cp` 或
  `docker run --rm <img> status`。

## 许可

上游 aTrust 二进制归深信服所有，受其许可约束；本项目的 supervisor 与脚本是 MIT。
