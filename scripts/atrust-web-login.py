#!/usr/bin/env python3
"""在 atrust-autologin 容器内驱动 Chromium 完成 aTrust 门户登录（含点选验证码、TOTP）。

参考 https://github.com/kenvix/aTrustLogin 的做法做了三处增强：

1. **会话复用（关键）**：门户支持 `tid` / `tid.sig` cookie，它代表「已通过验证码验证的
   设备」。登录成功后把整组 cookie 存盘，下次登录前先注入，服务端通常就不再要求验证码。
2. **TOTP 自动填**：给 `--totp-key` 就直接生成并填入动态口令，不用再人工输。
3. **登录后自动保存**：成功后立即回写 cookie 文件，保证下次复用。

脚本通过 remote debugging 端口接管容器里**已经在跑**的 Chromium，不新开进程，
沿用同一 profile，登录成功后的隧道行为与人工 VNC 登录一致。

关键顺序（顺序错了密码会被 Vue 重渲染清空，登录按钮点击无效）：
    注入会话 cookie -> 勾《用户协议》 -> 填账号 -> 最后填密码 -> 点登录

用法：
    python3 atrust-web-login.py --status
    python3 atrust-web-login.py                       # 注入会话并登录；必要时导出验证码后退出 10
    python3 atrust-web-login.py --coords "132,78 156,97 78,31"

退出码：
    0  已登录 / 登录成功
    10 需要验证码坐标（图已保存）
    11 需要 TOTP 但没有提供 --totp-key
    12 失败
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import struct
import sys
import time

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

CAPTCHA_W, CAPTCHA_H = 272, 192
AGREE_CLASS = "ix-checkbox-checked"
DEFAULT_SESSION_FILE = "/root/.atrust-data/atrust-web-session.json"
# 会话复用只认这几个；其余（sid 等）交给服务端重新签发更稳。
REUSE_COOKIES = ("tid", "tid.sig")


# ------------------------------------------------------------------ TOTP

def totp_now(secret: str, digits: int = 6, period: int = 30) -> str:
    """RFC 6238 TOTP（HMAC-SHA1），等价 pyotp.TOTP(secret).now()。"""
    key = base64.b32decode(secret.strip().replace(" ", "").upper() + "=" * ((8 - len(secret.strip()) % 8) % 8))
    counter = int(time.time()) // period
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


# ------------------------------------------------------------------ helpers

def attach(port: int):
    o = Options()
    o.add_experimental_option("debuggerAddress", f"127.0.0.1:{port}")
    return webdriver.Chrome(options=o)


def page_body(driver) -> str:
    try:
        return driver.find_element(By.CSS_SELECTOR, "body").text
    except Exception:
        return ""


def is_logged_in(driver) -> bool:
    url = (driver.current_url or "").lower()
    if "atrust" not in url:
        return False
    path = url.split("#", 1)[-1] if "#" in url else url
    return "login" not in path and "auth" not in path


def save_session(driver, path: str) -> int:
    host = driver.execute_script("return location.hostname")
    cookies = [c for c in driver.get_cookies() if c.get("name") in REUSE_COOKIES]
    if not cookies:
        return 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {"host": host, "saved_at": int(time.time()),
               "cookies": [{"name": c["name"], "value": c["value"]} for c in cookies]}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.chmod(path, 0o600)
    return len(cookies)


def restore_session(driver, path: str) -> int:
    """把 tid / tid.sig 注进当前页面；返回注入的条数。"""
    if not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    host = driver.execute_script("return location.hostname") or payload.get("host", "")
    n = 0
    for c in payload.get("cookies", []):
        try:
            driver.delete_cookie(c["name"])
        except Exception:
            pass
        try:
            driver.add_cookie({"name": c["name"], "value": c["value"],
                               "domain": host, "path": "/"})
            n += 1
        except Exception:
            pass
    if n:
        driver.refresh()
        time.sleep(2.5)
    return n


def find_password_input(driver):
    for el in driver.find_elements(By.CSS_SELECTOR, "input[type='password']"):
        if el.is_displayed():
            return el
    return None


def find_username_input(driver):
    for el in driver.find_elements(By.CSS_SELECTOR, "input[type='text']"):
        ph = el.get_attribute("placeholder") or ""
        if el.is_displayed() and "请输入" in ph and "密码" not in ph:
            return el
    for el in driver.find_elements(By.CSS_SELECTOR, "input[type='text']"):
        if el.is_displayed():
            return el
    return None


def read_input_value(driver, kind: str) -> str:
    """按类型读当前可见输入框的值。

    不用 WebElement.get_attribute("value")：这个页面每次按键都会重渲染，句柄失效后
    读回的是空字符串，会让人误判成"没写进去"，然后白跑一轮重试。
    """
    return driver.execute_script(
        """
        const kind = arguments[0];
        const all = Array.from(document.querySelectorAll('input')).filter(i => i.type === kind);
        // 优先用 placeholder 认出真正的框（页面里还有 150x20 的隐形辅助框）
        const byPh = all.find(i => /账号|账户|用户名|account|username/i.test(i.placeholder || ''));
        const pick = byPh || all.sort((a, b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0];
        return pick && pick.getBoundingClientRect().width > 0 ? pick.value : null;
        """,
        kind,
    ) or ""


def js_focus_input(driver, kind: str) -> bool:
    """按 placeholder 找到真正的输入框并在页内聚焦、清空。返回是否找到。"""
    return bool(driver.execute_script(
        """
        const kind = arguments[0];
        const all = Array.from(document.querySelectorAll('input')).filter(i => i.type === kind);
        const byPh = /账号|账户|用户名|account|username/i;
        const el = kind === 'text'
          ? (all.find(i => byPh.test(i.placeholder || ''))
             || all.sort((a, b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0])
          : all.sort((a, b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0];
        if (!el || el.getBoundingClientRect().width === 0) return false;
        el.focus();
        document.getSelection && el.select && el.select();
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        setter.call(el, '');
        el.dispatchEvent(new Event('input', {bubbles: true}));
        return true;
        """,
        kind,
    ))


def fill_field(driver, kind: str, text: str) -> str:
    """聚焦后用 CDP 插入文本，返回写入后的值。

    为什么不用 WebElement.send_keys：这个页面的输入框被 Vue 包了一层，元素句柄在每次
    重渲染后失效，send_keys 会打到已替换的节点（读回空），甚至叠加到旧内容上
    （16 位密码变成 32 位）。CDP 的 Input.insertText 走的是"当前焦点 + 真实输入事件"，
    既不依赖句柄，也能同步到 v-model。
    """
    if not js_focus_input(driver, kind):
        return ""
    driver.execute_cdp_cmd("Input.insertText", {"text": text})
    time.sleep(0.3)
    return read_input_value(driver, kind)


def type_into(driver, el, text: str, kind: str = "text") -> str:
    """聚焦元素后用真实键盘事件整体替换内容，返回写入后的 value。

    比 el.send_keys 稳：元素被重渲染替换时 WebElement.send_keys 会打进失效节点，
    而 ActionChains 走的是"当前焦点 + 键盘"，重渲染后焦点仍在同一个框里。
    真实按键也是唯一能让 Vue 的 model 同步的方式——只改 DOM 的 value 时点登录会
    被判定成"未输入密码"。
    """
    el.click()
    ActionChains(driver).key_down(Keys.CONTROL).send_keys("a").key_up(Keys.CONTROL) \
        .send_keys(Keys.DELETE).perform()
    time.sleep(0.15)
    ActionChains(driver).send_keys(text).perform()
    time.sleep(0.25)
    return read_input_value(driver, kind)


def fill_username(driver, username: str) -> str:
    for _ in range(2):
        el = find_username_input(driver)
        if el is None:
            break
        got = type_into(driver, el, username)
        if got == username:
            return got
        # 键盘没写进去时退回 JS 原生 setter
        got = fill_username_js(driver, username)
        if got == username:
            return got
        time.sleep(1)
    return ""


def fill_username_js(driver, username: str) -> str:
    """用 JS 原生 setter 写账号框，返回实际写入的值。

    为什么不用 send_keys：账号框一被 focus/clear 就触发 Vue 重渲染，WebElement
    句柄失效，send_keys 打进一个已被替换的节点，读回来是空字符串。
    """
    js = """
    const args = arguments[0];
    const inputs = Array.from(document.querySelectorAll('input')).filter(i => i.type === 'text');
    const user = inputs.find(i => /账号|账户|用户名|account|username/i.test(i.placeholder || ''))
      || inputs.sort((a, b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0];
    if (!user) return '';
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(user, args.username);
    user.dispatchEvent(new Event('input', {bubbles: true}));
    user.dispatchEvent(new Event('change', {bubbles: true}));
    return user.value;
    """
    return driver.execute_script(js, {"username": username}) or ""


def fill_password_keys(driver, password: str) -> int:
    """用真实键盘事件填密码，返回 DOM 里密码的长度。

    密码框必须走 send_keys：JS setter 只改 DOM 的 value，Vue 的 model 不会更新，
    点登录时页面仍判定"未输入密码"。真实按键事件才能同步到组件状态。
    """
    el = find_password_input(driver)
    if el is None:
        return -1
    got = type_into(driver, el, password, kind="password")
    return len(got)


def wait_login_form(driver, timeout: float = 25.0) -> bool:
    """等登录表单真正渲染出来（有可见的文本输入框）。

    恢复会话 cookie 之后 SPA 会先显示"温馨提示/下载客户端"这类视图，登录表单还没挂载。
    直接填表会打到一个不存在或宽度为 0 的节点上，读回全是空值。
    """
    end = time.time() + timeout
    while time.time() < end:
        try:
            if driver.execute_script(
                "return Array.from(document.querySelectorAll('input'))"
                ".some(i => i.type === 'text' && i.getBoundingClientRect().width > 0)"
            ):
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def dump_inputs(driver) -> str:
    return driver.execute_script(
        """
        const out = Array.from(document.querySelectorAll('input')).map(i => {
          const r = i.getBoundingClientRect();
          return {type: i.type, ph: i.placeholder, w: Math.round(r.width), h: Math.round(r.height), val: i.value};
        });
        return JSON.stringify({url: location.href, count: out.length, inputs: out});
        """
    ) or ""


def ensure_agreement(driver) -> bool:
    try:
        lbl = driver.find_element(By.CSS_SELECTOR, "label.ix-checkbox")
    except Exception:
        return False
    if AGREE_CLASS in (lbl.get_attribute("class") or ""):
        return True
    lbl.click()
    time.sleep(0.4)
    return AGREE_CLASS in (lbl.get_attribute("class") or "")


LOGIN_LABELS = {"登录", "登陆", "立即登录", "login", "log in", "signin", "sign in"}


def click_login(driver) -> bool:
    """点登录按钮。

    门户会按浏览器语言切换中英文，只匹配"登录"会在英文界面下静默失败（点了没反应，
    也不报错），所以中英标签都要覆盖，最后再退回"表单里唯一的主按钮"。
    """
    for b in driver.find_elements(By.XPATH, "//button"):
        try:
            if not b.is_displayed():
                continue
            label = (b.text or "").strip().replace(" ", "").lower()
            if label in LOGIN_LABELS:
                b.click()
                return True
        except Exception:
            continue
    # 兜底：登录面板里最宽的那个按钮
    try:
        cands = [b for b in driver.find_elements(By.CSS_SELECTOR, ".login-panel button, .login-form button")
                 if b.is_displayed()]
        if cands:
            widest = max(cands, key=lambda b: b.rect["width"])
            widest.click()
            return True
    except Exception:
        pass
    return False


def captcha_img(driver):
    els = [e for e in driver.find_elements(By.CSS_SELECTOR, ".graphcode-check--img")
           if e.is_displayed()]
    return els[0] if els else None


def wait_captcha(driver, timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        img = captcha_img(driver)
        if img is not None:
            return img
        time.sleep(0.5)
    return None


def grab_captcha(driver, out_path: str) -> str:
    img = captcha_img(driver)
    if img is None:
        return ""
    img.screenshot(out_path)
    m = re.search(r"请依次点击[^\n]*", page_body(driver))
    return m.group(0) if m else ""


def click_captcha(driver, coords: list[tuple[int, int]]) -> None:
    img = captcha_img(driver)
    if img is None:
        raise RuntimeError("验证码图片元素不存在")
    rect = img.rect
    sx = rect["width"] / CAPTCHA_W
    sy = rect["height"] / CAPTCHA_H
    # W3C: move_to_element_with_offset 的偏移相对元素可视中心
    for x, y in coords:
        dx = int(x * sx - rect["width"] / 2)
        dy = int(y * sy - rect["height"] / 2)
        ActionChains(driver).move_to_element_with_offset(img, dx, dy).click().perform()
        time.sleep(0.4)


def fill_totp(driver, code: str) -> bool:
    for el in driver.find_elements(By.CSS_SELECTOR, "input"):
        if not el.is_displayed():
            continue
        ph = (el.get_attribute("placeholder") or "") + (el.get_attribute("maxlength") or "")
        if "动态" in ph or "口令" in ph or el.get_attribute("maxlength") == "6":
            el.click()
            el.clear()
            el.send_keys(code)
            for b in driver.find_elements(By.XPATH, "//button"):
                if b.is_displayed() and (b.text or "").strip() in ("确定", "提交", "登录"):
                    b.click()
                    return True
            return True
    return False


# ------------------------------------------------------------------ main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=55555)
    ap.add_argument("--username", default=os.environ.get("ATRUST_USERNAME", ""))
    ap.add_argument("--password", default=os.environ.get("ATRUST_PASSWORD", ""))
    ap.add_argument("--totp-key", default=os.environ.get("ATRUST_TOTP_KEY", ""))
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--coords", nargs="*", default=None)
    ap.add_argument("--captcha-out", default="/tmp/atrust-web-captcha.png")
    ap.add_argument("--session-file", default=DEFAULT_SESSION_FILE)
    ap.add_argument("--no-reuse", action="store_true", help="不注入已保存的会话 cookie")
    args = ap.parse_args()

    driver = attach(args.port)

    if args.status:
        print(f"url={driver.current_url}")
        print(f"logged_in={is_logged_in(driver)}")
        print(f"session_file={args.session_file} exists={os.path.exists(args.session_file)}")
        return 0

    if is_logged_in(driver):
        n = save_session(driver, args.session_file)
        print(f"already-logged-in (saved {n} reuse cookies)")
        return 0

    # 1. 先注入历史会话（tid/tid.sig），服务端据此可能免验证码
    if not args.no_reuse and not args.coords:
        n = restore_session(driver, args.session_file)
        if n:
            print(f"restored {n} session cookies")
            if is_logged_in(driver):
                print("login-success (session reused, no captcha)")
                return 0

    # 2. 已有坐标：直接点验证码
    if args.coords:
        flat: list[tuple[int, int]] = []
        for token in args.coords:
            for item in token.replace(";", " ").split():
                xs, _, ys = item.partition(",")
                flat.append((int(xs), int(ys)))
        click_captcha(driver, flat)
        for _ in range(20):
            time.sleep(0.5)
            if is_logged_in(driver):
                n = save_session(driver, args.session_file)
                print(f"login-success (saved {n} reuse cookies)")
                return 0
        prompt = grab_captcha(driver, args.captcha_out)
        if prompt:
            print(f"captcha-still-present {prompt} image={args.captcha_out}")
            return 10
        print("login-failed:", driver.current_url)
        return 12

    # 3. 正常登录：勾协议 -> 账号 -> 密码 -> 点登录
    #    刷新后 SPA 可能还在重渲染，填完要校验，必要时重填。
    if not wait_login_form(driver):
        print("login-form-not-ready:", dump_inputs(driver))
        return 12
    print("agree:", ensure_agreement(driver))
    # 门户的账号框只收本地部分（域名前的用户名），域名由页面自己拼；写完整 UPN 会被
    # 规整回本地部分。所以这里要和页面保持一致，否则读回校验永远对不上。
    want_user = args.username.split("@")[0] if "@" in args.username else args.username
    got_user, pwd_len = "", -1
    for attempt in range(3):
        # 先读宽的那个真实输入框：门户通常已经把上次登录的本地账号预填好了，
        # 已经对了就别再碰它 —— 页面上还有 150x20 的隐形辅助框，写进去等于白写。
        current = read_input_value(driver, "text")
        if want_user and current != want_user:
            got_user = fill_field(driver, "text", want_user)
        else:
            got_user = current
        # 写账号框可能把密码清空，所以密码永远最后填，并且用真实按键事件。
        pwd_len = len(fill_field(driver, "password", args.password))
        if pwd_len > 0 and (not want_user or got_user == want_user):
            break
        print(f"fields unstable after fill (user={got_user!r} pwd_len={pwd_len}), retry {attempt + 1}")
        time.sleep(1.5)
    if pwd_len <= 0:
        print("password-not-set")
        return 12
    if want_user and got_user != want_user:
        print(f"username-not-set: expected {want_user!r} got {got_user!r}")
        return 12
    # 点登录前再确认：任何意外的重渲染都可能把密码清掉
    if len(fill_field(driver, "password", args.password)) <= 0:
        print("password-cleared-before-submit")
        return 12
    if not click_login(driver):
        print("login-button-not-found")
        return 12

    if wait_captcha(driver):
        prompt = grab_captcha(driver, args.captcha_out)
        print(f"need-captcha {prompt} image={args.captcha_out}")
        print('用 --coords "x1,y1 x2,y2 x3,y3" 重跑')
        return 10

    # 4. 可能要 TOTP
    time.sleep(1.5)
    if not is_logged_in(driver):
        body = page_body(driver)
        totp_inputs = [e for e in driver.find_elements(By.CSS_SELECTOR, "input[maxlength='6']")
                       if e.is_displayed()]
        needs_totp = bool(re.search(r"动态口令|动态密码|二次验证", body)) or bool(totp_inputs)
        if needs_totp:
            if not args.totp_key:
                print("need-totp (未提供 --totp-key):", body[:160].replace("\n", " | "))
                return 11
            code = totp_now(args.totp_key)
            print("totp:", code, "filled:", fill_totp(driver, code))
            for _ in range(20):
                time.sleep(0.5)
                if is_logged_in(driver):
                    break

    if is_logged_in(driver):
        n = save_session(driver, args.session_file)
        print(f"login-success (saved {n} reuse cookies)")
        return 0
    print("unknown-state:", driver.current_url, "|", page_body(driver)[:200].replace("\n", " | "))
    return 12


if __name__ == "__main__":
    sys.exit(main())
