#!/usr/bin/env python3
"""atrust-cdp.py — 对容器内 Chromium 走 CDP 做登录/诊断，不依赖 selenium。

为什么需要它：门户是 Vue SPA，输入框被包了一层，用 selenium 的元素句柄
（send_keys）会打到重渲染后的旧节点，密码叠成双倍或不生效。CDP 的
Input.insertText 走"当前焦点 + 真实输入事件"，既不依赖句柄也能同步 v-model。

在容器内运行（CDP 端口 55555 只监听容器内部）：
    docker cp scripts/atrust-cdp.py atrust-autologin:/tmp/
    docker exec atrust-autologin python3 /tmp/atrust-cdp.py state

子命令：
    state              页面 URL / 输入框 / 错误提示 / cookie（只读）
    clean [--keep-2fa] 清 cookie；默认只留 tid/tid.sig，--keep-2fa 额外保留 secondaryId
    login              用 ATRUST_USERNAME/ATRUST_PASSWORD 登录，打印 auth/psw 原始返回
    otp <code>         提交动态密码，并勾选「7 天免二次认证」
    save               把长期凭据写入会话文件
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

try:
    import websocket
except ImportError:
    sys.exit("需要 websocket-client：pip install websocket-client")

CDP_PORT = int(os.environ.get("ATRUST_CDP_PORT", "55555"))
PORTAL = "https://atrust.kingdee.com/portal/"
SESSION_FILE = os.environ.get("ATRUST_SESSION_FILE", "/root/.atrust-data/atrust-web-session.json")

# 长期凭据白名单。短会话（sid/sid-legacy/straceid/sdp_limit_auth_tag）一律不复用：
# 服务端会重新签发，沿用旧值会让它对正确密码返回「用户名或密码错误」并扣尝试次数。
TRUST_EXACT = {"tid", "tid.sig"}
TRUST_PATTERN = "secondaryId"


def trust_cookie(name: str, keep_2fa: bool = True) -> bool:
    if name in TRUST_EXACT:
        return True
    return keep_2fa and TRUST_PATTERN in name


class Page:
    def __init__(self, ws_url: str):
        self.ws = websocket.create_connection(ws_url, timeout=30)
        self._id = 0

    def call(self, method: str, params=None):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    def ev(self, expr: str):
        r = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return r.get("result", {}).get("value")

    def close(self):
        self.ws.close()


def page_ws_url() -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=10) as fh:
        targets = json.load(fh)
    for t in targets:
        if t.get("type") == "page" and "atrust" in (t.get("url") or ""):
            return t["webSocketDebuggerUrl"]
    for t in targets:
        if t.get("type") == "page":
            return t["webSocketDebuggerUrl"]
    raise SystemExit("没有找到 page target")


def hook_xhr(p: Page) -> None:
    p.ev("""(() => {
      window.__xhrLog = [];
      const open = XMLHttpRequest.prototype.open;
      const send = XMLHttpRequest.prototype.send;
      XMLHttpRequest.prototype.open = function (m, u) { this.__u = u; return open.apply(this, arguments); };
      XMLHttpRequest.prototype.send = function (body) {
        const rec = {u: this.__u, req: body ? String(body).slice(0, 400) : null};
        const self = this;
        this.addEventListener('load', () => {
          rec.status = self.status;
          rec.resp = String(self.responseText || '').slice(0, 600);
          window.__xhrLog.push(rec);
        });
        return send.apply(this, arguments);
      };
      return true;
    })()""")


def dump_xhr(p: Page, keep: str = "auth") -> None:
    raw = p.ev("JSON.stringify(window.__xhrLog || [])") or "[]"
    for rec in json.loads(raw):
        url = rec.get("u") or ""
        if keep and keep not in url:
            continue
        print(f"  {url[:78]} -> {rec.get('status')}")
        if rec.get("req"):
            print(f"     req : {rec['req'][:260]}")
        if rec.get("resp"):
            print(f"     resp: {rec['resp'][:340]}")


def fill(p: Page, kind: str, text: str) -> str:
    ok = p.ev("""(() => {
      const all = Array.from(document.querySelectorAll('input')).filter(i => i.type === %r);
      const el = all.sort((a,b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0];
      if (!el || el.getBoundingClientRect().width === 0) return '';
      el.focus();
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
      setter.call(el, '');
      el.dispatchEvent(new Event('input', {bubbles: true}));
      return el.value;
    })()""" % kind)
    if ok is None:
        return ""
    p.call("Input.insertText", {"text": text})
    time.sleep(0.3)
    return p.ev("""(() => {
      const all = Array.from(document.querySelectorAll('input')).filter(i => i.type === %r);
      const el = all.sort((a,b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0];
      return el ? (el.value || '') : '';
    })()""" % kind) or ""


def click(p: Page, pattern: str) -> str:
    return p.ev("""(() => {
      const re = new RegExp(%s, 'i');
      const btns = Array.from(document.querySelectorAll('button')).filter(b => b.getBoundingClientRect().width > 0);
      const hit = btns.find(b => re.test((b.textContent || '').trim()));
      if (!hit) return 'no-button:' + btns.map(b => (b.textContent||'').trim()).join('|');
      hit.click();
      return 'clicked:' + (hit.textContent || '').trim();
    })()""" % json.dumps(pattern))


# ------------------------------------------------------------------ 子命令

def cmd_state(p: Page) -> None:
    print("url:", p.ev("location.href"))
    print("-- 输入框 --")
    for i in json.loads(p.ev("""JSON.stringify(Array.from(document.querySelectorAll('input')).map(i => ({
        t: i.type, w: Math.round(i.getBoundingClientRect().width),
        ph: i.placeholder || '', len: (i.value || '').length })))""") or "[]"):
        print(f"   {i['t']:<9} w={i['w']:<4} ph={i['ph']!r:<20} len={i['len']}")
    print("-- 错误提示 --")
    print("  ", p.ev("""JSON.stringify((document.body.innerText||'').split('\\n')
        .filter(l => /错误|失败|锁定|过期|尝试|验证码|动态|incorrect|attempt|locked|expired/i.test(l)).slice(0,5))"""))
    print("-- cookie --")
    r = p.call("Network.getCookies", {"urls": [PORTAL]})
    for c in r.get("cookies", []):
        mark = "*" if trust_cookie(c["name"]) else " "
        print(f"  {mark} {c['name'][:66]:<66} len={len(c['value'])}")


def cmd_clean(p: Page, keep_2fa: bool) -> None:
    r = p.call("Network.getCookies", {"urls": [PORTAL]})
    cookies = r.get("cookies", [])
    removed = []
    for c in cookies:
        if trust_cookie(c["name"], keep_2fa):
            continue
        try:
            p.call("Network.deleteCookies", {"name": c["name"], "domain": c.get("domain"),
                                             "path": c.get("path", "/")})
            removed.append(c["name"])
        except Exception as exc:
            print("  delete fail:", c["name"], exc)
    print("删除:", sorted(set(removed)) or "无")
    print("保留:", sorted({c["name"] for c in cookies if trust_cookie(c["name"], keep_2fa)}) or "无（仅服务端重签）")
    p.call("Page.enable")
    p.call("Page.reload", {"ignoreCache": True})
    time.sleep(6)
    r = p.call("Network.getCookies", {"urls": [PORTAL]})
    print("重载后:", sorted({c["name"] for c in r.get("cookies", [])}))


def cmd_login(p: Page) -> None:
    user = os.environ.get("ATRUST_USERNAME", "")
    pwd = os.environ.get("ATRUST_PASSWORD", "")
    if not user or not pwd:
        raise SystemExit("需要 ATRUST_USERNAME / ATRUST_PASSWORD")
    # 门户账号框只收本地部分，域名由页面自己拼
    local = user.split("@")[0] if "@" in user else user

    hook_xhr(p)
    cur = p.ev("""(() => {
      const all = Array.from(document.querySelectorAll('input')).filter(i => i.type === 'text');
      const el = all.sort((a,b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0];
      return el ? (el.value || '') : '';
    })()""")
    if cur != local:
        print("account:", repr(fill(p, "text", local)))
    else:
        print("account:", repr(cur), "(已预填，不动)")
    got = fill(p, "password", pwd)
    print("password len:", len(got), "match:", got == pwd)

    print("agree:", p.ev("""(() => {
      if (document.querySelector('.ix-checkbox-checked')) return 'already';
      const l = document.querySelector('label.ix-checkbox') || document.querySelector('.ix-checkbox');
      if (l) { l.click(); return 'clicked'; }
      return 'not-found';
    })()"""))

    if p.ev("""(() => {
      const all = Array.from(document.querySelectorAll('input')).filter(i => i.type === 'password');
      const el = all.sort((a,b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0];
      return el ? el.value : '';
    })()""") != pwd:
        fill(p, "password", pwd)
        print("password refilled")

    print("submit:", click(p, "^(登录|登陆|log ?in|sign ?in)$"))
    for _ in range(20):
        time.sleep(1.5)
        url = p.ev("location.href") or ""
        if "login" not in url:
            break
    print("\n-- 请求 --")
    dump_xhr(p)
    print("\nurl:", p.ev("location.href"))


def cmd_otp(p: Page, code: str) -> None:
    hook_xhr(p)
    print("remember-7d:", p.ev("""(() => {
      const boxes = Array.from(document.querySelectorAll('input[type=checkbox]'));
      const cb = boxes.find(i => i.closest('.ix-checkbox')) || boxes[0];
      if (!cb) return 'not-found';
      const box = cb.closest('.ix-checkbox') || cb;
      const on = () => box.className.includes('checked') || cb.checked;
      if (!on()) box.click();
      return on() ? 'checked' : 'still-unchecked';
    })()"""))
    print("code:", repr(fill(p, "text", code)))
    print("submit:", click(p, "^(ok|确定|提交|完成|continue|confirm|submit|next)$"))
    for _ in range(20):
        time.sleep(1.5)
        url = p.ev("location.href") or ""
        if "radiusAuth" not in url and "login" not in url:
            break
    print("\n-- 请求 --")
    dump_xhr(p)
    print("\nurl:", p.ev("location.href"))
    print("txt:", p.ev("""JSON.stringify((document.body.innerText||'').split('\\n').filter(l=>l.trim()).slice(0,8))"""))


def cmd_save(p: Page) -> None:
    r = p.call("Network.getCookies", {"urls": [PORTAL]})
    # 按名去重：同名多值回注进浏览器会让服务端拿到矛盾的会话标识，
    # 进而把正确密码判成错误（见 dedupe_cookies 那段说明）。
    picked: dict[str, dict] = {}
    for c in r.get("cookies", []):
        if not trust_cookie(c["name"]):
            continue
        name = c["name"]
        old = picked.get(name)
        if old is None or len(c.get("domain") or "") > len(old.get("domain") or ""):
            picked[name] = c
    cookies = list(picked.values())
    if not cookies:
        print("没有可保存的长期凭据")
        return
    os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
    with open(SESSION_FILE, "w", encoding="utf-8") as fh:
        json.dump({"host": "atrust.kingdee.com", "saved_at": int(time.time()),
                   "cookies": [{"name": c["name"], "value": c["value"]} for c in cookies]}, fh)
    os.chmod(SESSION_FILE, 0o600)
    print(f"已保存 {len(cookies)} 条 -> {SESSION_FILE}")
    for c in cookies:
        print(f"  {c['name'][:64]:<64} len={len(c['value'])}")


def main() -> int:
    args = sys.argv[1:]
    cmd = args[0] if args else "state"
    p = Page(page_ws_url())
    try:
        if cmd == "state":
            cmd_state(p)
        elif cmd == "clean":
            cmd_clean(p, "--keep-2fa" in args)
        elif cmd == "login":
            cmd_login(p)
        elif cmd == "otp":
            if len(args) < 2:
                raise SystemExit("用法: otp <6位动态密码>")
            cmd_otp(p, args[1])
        elif cmd == "save":
            cmd_save(p)
        else:
            raise SystemExit(__doc__)
    finally:
        p.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
