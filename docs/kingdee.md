# 金蝶专用版（Kingdee Edition）

本仓库的默认落地目标是**金蝶 aTrust 租户**。仓库本体仍是通用的 aTrust Lite
Gateway，这个文件记录的是针对该租户做过的实测结论、默认值和运维流程。

通用能力见 [`../README.zh-CN.md`](../README.zh-CN.md)；图形验证码协议细节见
[`atrust-captcha-interface.md`](atrust-captcha-interface.md)；上游包清单见
[`upstream/atrust-2.5.16.20-linux-amd64.md`](upstream/atrust-2.5.16.20-linux-amd64.md)。

---

## 1. 与通用版的差异

| 项 | 通用版 | 金蝶专用版 |
| --- | --- | --- |
| 主认证路径 | SDK `atrust_sync_login_by_pwd` | **浏览器自动化**（SDK 路径被验证码卡死，仅作诊断） |
| 图形验证码 | 不考虑 | 强制点选式，必须处理 |
| 二次认证 | SMS / TOTP 可选 | 服务端 `skipSecondaryAuthStatus=1`，实测不索要；TOTP 能力已备好 |
| 上游包版本 | 用户自带 | 锁定 `2.5.16.20`（sha256 校验） |
| 隧道形态 | host-native 或 Docker | Docker（`atrust-autologin`） |
| 默认配置 | `helper.env` 模板 | [`../profiles/kingdee.env`](../profiles/kingdee.env) |

## 2. 为什么 SDK 路径走不通

`libaTrustSDK.so` 导出 27 个 `atrust_*` 函数，**没有任何验证码入口**，
`atrust_sync_login_by_pwd` 的签名只有 user / password / flag / auth_type 四个参数。
金蝶租户在密码环节强制图形验证码，服务端直接回：

```
code: 75500000
message: "The characters has expired. Please try again"
data: {"graphCheckCodeEnable": 1, "currentService": "auth/psw"}
```

重试没有任何意义——连续失败 10 次会锁账号。所以本项目改为在容器里跑 Chromium，
由脚本填表、点验证码，把 `tid` / `tid.sig` 这套"可信设备"凭据持久化下来，
之后重登不再需要验证码。

## 3. 认证链

```
browser(Chromium in container)
  └─ authConfig            拿 sid / sid.sig / straceid / csrfToken
     └─ checkCode          取 272×192 点选验证码（首次设备才有）
        └─ auth/psw        RSA(pwd_antiReplayRand) + coordinates
           └─ reportEnv   环境上报
              └─ authCheck
                 └─ accessCheck  → 隧道建立
```

首次之后 `tid` / `tid.sig` 命中，`checkCode` 整步被跳过。

## 4. 部署步骤

### 4.1 取上游包

```bash
bash scripts/fetch-atrust-deb.sh --version 2.5.16.20 \
  --accept-upstream-license --out ./aTrustInstaller_amd64.deb
```

脚本会校验 `sha256 = f5fb4939…e0d9` 和字节数 `144354734`，对不上直接失败。

### 4.2 初始化 runtime root

```bash
bash scripts/init-atrust-runtime.sh \
  --atrust-deb ./aTrustInstaller_amd64.deb \
  --sha256 f5fb4939ef1423252d3451e9eee7c500970e114ac65bd94288b78feaaf1de0d9 \
  --accept-upstream-license --out-root ./atrust-lite-root
```

### 4.3 起容器

```bash
docker run -d --name atrust-autologin --restart unless-stopped \
  --device /dev/net/tun --cap-add NET_ADMIN \
  -p 1081:1080 -p 8888:8888 -p 5901:5901 \
  -v /srv/atrust-autologin/root:/root \
  kenvix/docker-atrust-autologin
```

`-v /srv/atrust-autologin/root:/root` 是关键：容器可写层重建会丢，但
`/root/.atrust-data/` 和 `/root/.aTrust/` 落在宿主上就不会丢。

### 4.3b 已发布的镜像（可选）

上面那步用的是上游的 `kenvix/docker-atrust-autologin`（带 VNC/浏览器，方便过验证码）。
如果要的是**只有 SDK 的瘦运行时**，本仓库构建的镜像已发布：

```bash
docker pull yimiaoxiehou/atrust-lite-gateway:2.5.16.20
# 或 :latest
```

| 项 | 值 |
| --- | --- |
| 镜像 | `yimiaoxiehou/atrust-lite-gateway:2.5.16.20` / `:latest` |
| 平台 | `linux/amd64` |
| 压缩体积 / 解压体积 | 107 MB / 400 MB |
| 基础镜像 | `scratch`（无 shell、无 python、无浏览器） |
| digest | `sha256:2328696a1befc01fffb34cc246dc286ba5b7e33cddfacde43efe4ccb8d658755` |
| 内容 | 裁过的 runtime root + `atrust-lite-supervisor`，GUI 资源 `resources/app`、`resources/shell` 已剔除 |

```bash
docker run -d --name atrust-lite --restart unless-stopped \
  --device /dev/net/tun --cap-add NET_ADMIN \
  --env-file /etc/atrust-vpn/runtime.env \
  -p 1080:1080 \
  yimiaoxiehou/atrust-lite-gateway:2.5.16.20
```

⚠️ 该镜像**内含深信服 aTrust 的专有二进制**，仓库本身（git）不分发它们，镜像只是
把本地 `.deb` 的裁剪结果打进去。下载/使用前请确认你的授权范围。这个瘦镜像**没有浏览器**，
所以遇到强制图形验证码时仍然要靠 4.3/4.4 的 `atrust-autologin` 容器过一次。

构建方式（本地，需要 `.deb`）：

```bash
bash scripts/build-runtime-image.sh \
  --atrust-deb ./aTrustInstaller_amd64.deb \
  --sha256 f5fb4939ef1423252d3451e9eee7c500970e114ac65bd94288b78feaaf1de0d9 \
  --accept-upstream-license \
  --tag yimiaoxiehou/atrust-lite-gateway:2.5.16.20
```

### 4.4 首次登录

首次这台设备会被判为新设备，必须过一次图形验证码。两种方式：

```bash
# A. 有 VNC：连 5901 手点
# B. 无 VNC：脚本点选
python3 scripts/atrust-captcha.py fetch --out /tmp/cap.png   # 看图读坐标
bash scripts/atrust-relogin.sh --coords "132,78 156,97 78,31"
```

成功后 `tid` / `tid.sig` 会存进 `/root/.atrust-data/atrust-web-session.json`
（宿主侧 `/srv/atrust-autologin/root/.atrust-data/`）。

### 4.4b 二次认证（动态密码 / Radius Token）

密码通过后，服务端可能再要求一道二次认证：

```
auth/psw  → code:0 "Password-based authentication succeeded"
auth/authCheck → nextService: auth/token   # 动态密码认证
auth/token → code:0, onlineInfo.isOnline=true
```

这一页的界面细节容易踩坑：

- 提交按钮在英文界面下就是 **`OK`**，不带"登录/确定"字样，正则只匹配中文会漏
- 有一个 **「同浏览器 7 天免二次认证」** 勾选框，勾上后服务端下发
  `<unitid>secondaryId<user>`（有效期 7 天）。这组 cookie 已纳入复用名单，
  带上它后面 7 天就不用再收动态密码
- 动态密码是 RADIUS 令牌，时效很短，拿到码要立刻提交

```bash
# 有 TOTP base32 密钥就能全自动
echo 'ATRUST_TOTP_KEY=<base32>' >> /etc/atrust-vpn/runtime.env
```

### 4.4c Cookie 卫生：别把上一轮的会话留着

这是最费时间的一个坑，写在这里省得重复踩：

**把上一次登录留下的 `sid` / `sid-legacy` / `straceid` / `sdp_limit_auth_tag`
（以及它们的 `.sig`）留在浏览器里，服务端会拿到互相矛盾的会话标识，
把完全正确的密码判成「用户名或密码错误，您还有 N 次尝试的机会」。**

注意它有两条特征，很容易误判成密码错了：

- 服务端确实返回密码错误，还会**扣减尝试次数**
- `authConfig` 返回 `domains: ["local","kingdee.gbl"]`、`defaultDomain: local`，
  看起来很像"认证域选错"，但实际 `rememberFirstAuth` 是正确的 `kingdee.gbl`/ldap

判据是：只带 `tid`/`tid.sig` 重来一次，同一个密码就 `code:0` 通过。
所以复用的白名单只保留长期凭据（`tid`、`tid.sig`、`secondaryId` 系列），
短会话一律让服务端重新签发。

清理方式（保留长期凭据）：

```bash
# 在容器内，对着活着的浏览器执行
python3 - <<'PY'
# 删除除 tid/tid.sig/secondaryId 之外的全部 cookie，然后 Page.reload
PY
```

> 排查顺序建议：先清 cookie 再怀疑密码。否则一次落 1 次尝试机会，
> 逼近账号锁定阈值。

### 4.5 验证

```bash
bash scripts/atrust-relogin.sh --check          # 期望 exit 0
curl -x socks5h://127.0.0.1:1081 telnet://<内网host>:<port>   # 应能握手
```

`--check` 只做探测，退出码就两个：`0` 隧道正常 · `1` 不通。
真正重登（不带 `--check`）才可能返回 `10` 需要验证码坐标 · `11` 需要 TOTP ·
`12` 登录或容器状态有问题。

不带 `--check` 时，脚本会先探测一次：通了就直接退出，不会重复登录。探测目标优先取
`ATRUST_HEALTH_TARGET`（环境变量或 `runtime.env` 均可）；两个地方都没有配置时只做
SOCKS 存活探测并明确标注"未做端到端验证"，不会拿占位地址当真实目标去判死。

### 4.6 免代理访问内网（gost 透明路由）

隧道起来后，只有显式带 `-x socks5h://127.0.0.1:1081` 的程序才走内网。
若希望 `psql`、JDBC、Go 程序等**不加任何代理参数**就能连 `172.18.64.0/24`、`172.18.65.0/24`，
用 gost 的 `red` 监听器 + `nat REDIRECT` 做本机透明代理。

完整链路是双跳：本机 → `gost red`(127.0.0.1:8421) → aTrust SOCKS5(127.0.0.1:1081) → 内网 SS 节点 → 目标。
第二跳必须经过第一跳，因为 SS 节点本身就在内网；因此宿主侧只会直连 `127.0.0.1:1081`，
不会自己向 `172.18.x` 发起 TCP，**透明代理不会自我迴圈，不需要 `so_mark`**。

`~/.config/gost/gost.yml` 里加一个服务（与 `socks5` 服务共用同一个 `chain`）：

```yaml
services:
  - name: socks5
    addr: ":8899"
    handler: {type: socks5, chain: atrust-ss-chain}
    listener: {type: tcp}

  - name: atrust-red
    addr: ":8421"
    handler: {type: red, chain: atrust-ss-chain}
    listener: {type: red}
```

然后建立 nat 规则：

```bash
sudo bash scripts/atrust-route-sync.sh up
sudo ATRUST_HEALTH_TARGET=<内网host:5432> bash scripts/atrust-route-sync.sh status
```

规则内容（脚本维护名为 `ATRUST_RED` 的链）：

```
-A OUTPUT -p tcp -j ATRUST_RED -m comment --comment atrust-lite-gateway
-A ATRUST_RED -d 127.0.0.0/8      -j RETURN
-A ATRUST_RED -d 172.18.64.0/24   -p tcp -j REDIRECT --to-ports 8421
-A ATRUST_RED -d 172.18.65.0/24   -p tcp -j REDIRECT --to-ports 8421
```

几个刻意的设计：

- **fail-closed**：gost 没起来时规则照样装，内网连接直接被拒，而不是从默认网关漏到公网。
- **幂等**：`up` 可反复执行，`OUTPUT` 跳转只会有一条；`down` 精确拆除。
- **开机自启**：`gost.service` 是用户级服务，`loginctl enable-linger <user>` 后才能开机自启；
  再加一个 oneshot 单元在早期把规则装上（与 gost 解耦，靠 fail-closed 兜底）：

```bash
# /etc/systemd/system/atrust-route.service
[Unit]
Description=aTrust lite gateway transparent route
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/bash /opt/atrust-lite-gateway/scripts/atrust-route-sync.sh up
ExecStop=/usr/bin/bash /opt/atrust-lite-gateway/scripts/atrust-route-sync.sh down

[Install]
WantedBy=multi-user.target
```

> 只覆盖本机 `OUTPUT` 链（TCP）。容器内进程走 `FORWARD`，不在此范围；
> 需要时把 `REDIRECT` 加到 `PREROUTING` 并打开网桥的 `route_localnet`，
> 但那会让容器能访问宿主 `127.0.0.1`，默认不做。

## 5. 自愈

把 `--check` 挂到定时任务上，隧道断了自动重登：

```bash
# /etc/systemd/system/atrust-relogin.service
[Unit]
Description=aTrust trusted-device relogin

[Service]
Type=oneshot
Environment=ATRUST_HEALTH_TARGET=<内网host:port>
ExecStart=/usr/local/sbin/atrust-relogin.sh

# /etc/systemd/system/atrust-relogin.timer
[Unit]
Description=Probe aTrust tunnel every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
```

脚本本身是幂等的：隧道正常时直接 exit 0，不会触发登录。

## 6. 已知限制

- **可信设备凭据有效期由服务端决定**。`tid` 失效后一定会重新要验证码，此时
  `--check` 会返回 `10`，需要人工过一次。
- 容器重建会丢可写层里的 `aTrust` 状态（已注册设备信息）。所以 `/root` 必须挂宿主
  卷——否则每次重建都等于新设备，永远在过验证码。
- `atrust-captcha.py` 的纯 HTTP 路径在 `authCheck` 这一步会被服务端以
  `75510008` 拒绝（环境上报内容不被接受）。它只适合用来**取验证码 / 验证密码**，
  完整的免浏览器登录没有打通，不要在这里浪费时间。
- 宿主上如果还跑着原生 aTrust 客户端，两边会抢 `/dev/net/tun` 和设备注册信息。
  二选一。
- **docker 默认网段会吞掉内网路由**。若宿主上有 docker 网络落在 `172.18.0.0/16`
  （很常见），它的直连路由比 aTrust 下发的更具体，会优先命中，表现为"内网完全不通"。
  把该网络改到别的网段再重建即可（`172.29.0.0/16` 之类）。用
  `ip route get <内网host>` 确认命中的是哪条路由。
- 透明路由只覆盖宿主 `OUTPUT` 链的 TCP。UDP 与容器内流量不在此范围。
