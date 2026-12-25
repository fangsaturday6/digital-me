"""网站账号（DESIGN Q73）：存网址、账号、密码；登录过期时由程序在专用窗口里登录，密码不经过模型。

- 存在 ~/.config/me/<用户>.sites.json（0600），这个目录权限规则和沙箱都不让模型读；页面上只进不出。
- 只在存的那个登录网址上填：程序自己新开一个标签、自己打开网址，跳到别的域名就不填。模型在别的标签里做过什么都影响不到这一页。
- 填、点登录、等结果是一口气做完的，中间模型的浏览器操作一律等着（BUSY）；没登进去就把密码框清空，关掉标签。
- 有验证码、扫码、短信的，不填，请本人在专用窗口里登录。"""
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import browser, cdp, config, settings

BUSY = threading.Lock()
MAX = 100

LOOK = """() => {
  if (document.readyState !== 'complete') return null;
  const seen = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
  const pw = [...document.querySelectorAll('input[type=password]')].filter(seen);
  const word = e => [e.placeholder, e.name, e.id, e.getAttribute('aria-label'), e.className].join(' ');
  const code = [...document.querySelectorAll('input')].some(e => seen(e) && e.type !== 'hidden' && /验证码|captcha|verif|otp|sms/i.test(word(e)))
    || [...document.querySelectorAll('img,canvas,iframe')].some(e => seen(e) && /captcha|geetest|recaptcha|verifycode/i.test([e.src, e.id, e.className].join(' ')));
  return {host: location.hostname, proto: location.protocol, pw: pw.length, code};
}"""
FILL = """(host, user, pass) => {
  if (location.hostname !== host) return 'host';
  const seen = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
  const pw = [...document.querySelectorAll('input[type=password]')].find(seen);
  if (!pw) return 'nopw';
  const box = pw.form || document;
  const names = [...box.querySelectorAll('input')].filter(e => seen(e) && ['text', 'email', 'tel', ''].includes(e.getAttribute('type') || '')
    && (pw.compareDocumentPosition(e) & Node.DOCUMENT_POSITION_PRECEDING));
  const set = (e, v) => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(e, v);
    e.dispatchEvent(new Event('input', {bubbles: true})); e.dispatchEvent(new Event('change', {bubbles: true})); };
  if (names.length) set(names[names.length - 1], user);
  set(pw, pass);
  return new Promise(ok => setTimeout(() => {
    const text = e => (e.innerText || e.value || '').replace(/\\s/g, '');
    const btns = [...box.querySelectorAll('button,input[type=submit],input[type=button],a,[role=button]')].filter(seen);
    const b = btns.find(e => /^(立即|账号|安全)?(登录|登陆|login|signin|logon)$/i.test(text(e))) || btns.find(e => e.type === 'submit');
    ok('done');
    if (b) b.click(); else if (pw.form) pw.form.requestSubmit();
  }, 200));
}"""
CLEAR = "() => { document.querySelectorAll('input[type=password]').forEach(e => { e.value = ''; }); return true; }"


def path(cfg):
    return config.KEYS / f"{cfg.user}.sites.json"


def load(cfg):
    try:
        d = json.loads(path(cfg).read_text(encoding="utf-8"))
        return [x for x in d if isinstance(x, dict)] if isinstance(d, list) else []
    except (OSError, ValueError):
        return []


def _write(cfg, rows):
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False)
    os.replace(tmp, p)


def _host(url):
    try:
        u = urlsplit(url)
        return (u.hostname or "").lower() if u.scheme in ("http", "https") else ""
    except ValueError:
        return ""


def to_json(cfg):
    return {"list": [{"id": x["id"], "name": x["name"], "url": x["url"], "username": x["username"], "last": x.get("last", 0),
                      "error": x.get("error", "")} for x in load(cfg)], "blocked": _block(cfg)}


def _block(cfg):
    s = settings.load(cfg)
    return "" if s["browser"] else settings.LOCK_WHY if cfg.guest else "「浏览器」没开，在「设置 → 权限」里打开"


def show_browser(cfg):
    with BUSY:
        if why := _block(cfg):
            return {"ok": False, "error": why}
        if settings.load(cfg)["disabled"]:
            return {"ok": False, "error": "账号已停用"}
        if not browser.show():
            return {"ok": False, "error": "没能显示专用窗口，请检查浏览器是否已安装，再试一次。"}
        return {"ok": True}


def save(cfg, body, sid=""):
    name, url = " ".join(str(body.get("name") or "").split()), str(body.get("url") or "").strip()
    user, pw = str(body.get("username") or "").strip(), body.get("password") or ""
    if url and "://" not in url:
        url = "https://" + url
    rows = load(cfg)
    old = next((x for x in rows if x["id"] == sid), None)
    if sid and not old:
        return {"ok": False, "error": "找不到这个账号"}
    if not 1 <= len(name) <= 30:
        return {"ok": False, "field": "name", "error": "写个名字，30 个字以内"}
    if any(x["name"] == name and x["id"] != sid for x in rows):
        return {"ok": False, "field": "name", "error": "这个名字已经有了"}
    if not _host(url) or len(url) > 1000:
        return {"ok": False, "field": "url", "error": "写登录页的网址"}
    if not 1 <= len(user) <= 200:
        return {"ok": False, "field": "username", "error": "写登录用的账号"}
    if not isinstance(pw, str) or len(pw) > 500 or not (pw or old):
        return {"ok": False, "field": "password", "error": "写密码"}
    if old and not pw and _host(old["url"]) != _host(url):      # 不然改个网址就能把旧密码填到别处去
        return {"ok": False, "field": "password", "error": "换了网站，密码要重新填"}
    if not old and len(rows) >= MAX:
        return {"ok": False, "error": f"最多 {MAX} 个"}
    row = {"id": sid or os.urandom(4).hex(), "name": name, "url": url, "username": user, "password": pw or old["password"]}
    _write(cfg, [row if x["id"] == sid else x for x in rows] if old else rows + [row])
    return {"ok": True, "id": row["id"]}


def delete(cfg, sid):
    rows = load(cfg)
    left = [x for x in rows if x["id"] != sid]
    if len(left) == len(rows):
        return {"ok": False, "error": "找不到这个账号"}
    _write(cfg, left)
    return {"ok": True}


def find(cfg, q):
    """按名字或网址找一个：全等 → 域名（含子域名）→ 名字里带这几个字且只有一个。"""
    rows, q = load(cfg), str(q or "").strip().lower()
    h = _host(q if "://" in q else "https://" + q) if re.search(r"\w\.\w", q) else ""
    for ok in (lambda x: x["name"].lower() == q or x["id"] == q, lambda x: h and _host(x["url"]) == h,
               lambda x: h and ("." + h).endswith("." + _host(x["url"])), lambda x: q and (q in x["name"].lower() or x["name"].lower() in q)):
        got = [x for x in rows if ok(x)]
        if len(got) == 1:
            return got[0]
    return None


def _mark(cfg, sid, error):
    rows = load(cfg)
    for x in rows:
        if x["id"] == sid:
            x.update(last=int(time.time()), error=error)
    _write(cfg, rows)


def login(cfg, q, tab_cls=cdp.Tab, ensure=browser.ensure):
    """在专用窗口里登录。返回 {ok, text}，text 是给模型和本人看的一句话，绝不带密码和原始报错。"""
    why = _block(cfg)
    if why:
        return {"ok": False, "text": why}
    x = find(cfg, q)
    if not x:
        names = "、".join(f"{r['name']}（{_host(r['url'])}）" for r in load(cfg))
        return {"ok": False, "text": f"没存「{q}」的账号" + (f"，存着的有：{names}" if names else "") + f"。请{cfg.me}在专用窗口里登录，或在「设置 → 网站账号」里加上"}
    with BUSY:
        if not ensure():
            return {"ok": False, "text": "专用浏览器窗口没开起来"}
        tab = None
        try:
            tab = tab_cls(browser.PORT)
            ok, text = _do(tab, x)
        except (cdp.CDPError, OSError, ValueError, KeyError) as e:
            print(f"自动登录没成 {x['name']}：{type(e).__name__}", flush=True)
            ok, text = False, "没连上这个网站"
        finally:
            if tab:
                tab.close()
    _mark(cfg, x["id"], "" if ok else text)
    return {"ok": ok, "text": f"「{x['name']}」{text}" + ("" if ok else f"，请{cfg.me}在专用窗口里登录一次")}


def _do(tab, x):
    host = _host(x["url"])
    tab.call("Page.navigate", url=x["url"])
    p = tab.wait(LOOK, timeout=25)
    if not p:
        return False, "网页没打开"
    for _ in range(10):      # 登录框常常是页面脚本后画的
        if p["pw"] or p["code"]:
            break
        time.sleep(0.4)
        p = tab.wait(LOOK, timeout=5) or p
    if not p["pw"]:
        return (False, "这一页要扫码或验证码") if p["code"] else (True, "已经是登录状态，刷新页面就能接着用") if p["host"] == host \
            else (False, "登录页跳到了别的网站，没填密码")
    if p["host"] != host or (x["url"].startswith("https:") and p["proto"] != "https:"):
        return False, "登录页跳到了别的网站，没填密码"
    if p["code"]:
        return False, "登录要验证码"
    if tab.js(FILL, host, x["username"], x["password"]) != "done":
        return False, "没找到登录框"
    end = time.time() + 15
    while time.time() < end:
        time.sleep(0.5)
        p = tab.wait(LOOK, timeout=5)
        if p and p["code"]:
            break
        if p and not p["pw"]:
            time.sleep(0.8)      # 有的网站先收起登录框再报错，再看一眼
            p = tab.wait(LOOK, timeout=5)
            if p and not p["pw"] and not p["code"]:
                return True, "登录好了，刷新页面就能接着用"
    try:
        tab.js(CLEAR)
    except cdp.CDPError:
        pass
    return False, "登录要验证码" if p and p["code"] else "没登进去，账号或密码可能不对"
