"""日常 Chrome 的 Outlook 网页。仅显式连接时发起授权，定时任务不能自行重连。"""
import base64
import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import cdp

PORT_FILE = Path.home() / "Library/Application Support/Google/Chrome/DevToolsActivePort" if sys.platform == "darwin" else None
ORIGIN = "https://outlook.live.com"
RECONNECT = "Chrome 已断开，请在「账号」中重新连接 Outlook"
LOGIN = "请用日常 Chrome 打开并登录 Outlook 收件箱"
_lock = threading.RLock()
_browser = None


class ChromeError(Exception):
    """只对外提供安全错误，不回显浏览器路径、网页内容、脚本或参数。"""


def _endpoint():
    if PORT_FILE is None:
        raise ChromeError("当前浏览器接入仅支持 Mac 上的 Chrome")
    try:
        with PORT_FILE.open("r", encoding="ascii") as f:
            port, path = f.read(512).splitlines()
        if port.isdecimal() and 1024 <= int(port) <= 65535 and re.fullmatch(r"/devtools/browser(?:/[\w-]+)?", path):
            return int(port), path
    except (OSError, ValueError):
        pass
    raise ChromeError("请在日常 Chrome 的 chrome://inspect/#remote-debugging 中允许远程调试，再点连接")


def _outlook(url):
    if not isinstance(url, str) or not url.startswith(ORIGIN + "/mail/") or re.search(r"[\s\\\x00-\x1f]", url):
        return False
    path = unquote(urlsplit(url).path)
    return "\\" not in path and not any(x in (".", "..") for x in path.split("/"))


class _Browser(cdp.Tab):
    """复用 Tab 的 WebSocket 帧处理，用 sessionId 区分页面。全程仅连接本机。"""

    def __init__(self):
        port, path = _endpoint()
        self.n, self.buf = 0, b""
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            self.sock.settimeout(45)
            self._handshake(port, path)
            self.sock.settimeout(30)
        except BaseException:
            self.close()
            raise

    def _handshake(self, port, path):
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buf and len(self.buf) < 16384:
            self._more()
        head, sep, self.buf = self.buf.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        if not sep or lines[0].split()[1:2] != [b"101"] or not any(
                x.partition(b":")[0].lower() == b"sec-websocket-accept" and x.partition(b":")[2].strip() == accept
                for x in lines[1:]):
            raise ChromeError("Chrome 没有允许连接，请在 Chrome 确认后重试")

    def call(self, method, *, session="", **params):
        self.n += 1
        req = {"id": self.n, "method": method, "params": params, **({"sessionId": session} if session else {})}
        self._send(1, json.dumps(req).encode())
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            item = json.loads(self._recv())
            if item.get("id") != self.n:
                continue
            if "error" in item:
                raise ChromeError(f"Chrome 无法完成 {method}，请检查 Outlook 页面")
            return item["result"]
        raise TimeoutError

    def close(self):
        self.sock.close()


def connect():
    """显式连接，等 Chrome 自己的授权提示。多次调用复用已授权的连接。"""
    global _browser
    with _lock:
        if _browser is not None:
            try:
                _browser.call("Browser.getVersion")
                return
            except (cdp.CDPError, OSError, ValueError, KeyError, TypeError, AttributeError):
                disconnect()
        try:
            _browser = _Browser()
        except (cdp.CDPError, OSError):
            raise ChromeError("未能连接日常 Chrome，请确认 Chrome 已打开并允许本次连接") from None


def connected():
    return _browser is not None


def disconnect():
    global _browser
    with _lock:
        browser, _browser = _browser, None
        if browser is not None:
            browser.close()


def _existing(browser):
    targets = browser.call("Target.getTargets")["targetInfos"]
    pages = [t for t in targets if t.get("type") == "page" and _outlook(t.get("url"))]
    if not pages:
        raise ChromeError(LOGIN)
    for page in pages:
        if re.fullmatch(r"/mail/(?:\d+/)?(?:inbox/?)?", urlsplit(page["url"]).path, flags=re.IGNORECASE):
            return page["targetId"]
    return pages[0]["targetId"]


def _world(browser, session, temporary):
    deadline = time.monotonic() + 20
    while True:
        frame = browser.call("Page.getFrameTree", session=session)["frameTree"]["frame"]
        if _outlook(frame["url"]):
            break
        if not temporary or frame["url"] not in ("", "about:blank") or time.monotonic() >= deadline:
            raise ChromeError(LOGIN)
        time.sleep(0.2)
    ctx = browser.call("Page.createIsolatedWorld", session=session, frameId=frame["id"], worldName="me-outlook")
    return ctx["executionContextId"]


def _evaluate(browser, session, fn, args, temporary):
    context = _world(browser, session, temporary)
    # 再核对一次脚本实际所在的页面，避免用户在附加与执行之间切换网址。
    script = ("(async()=>{if (location.origin !== 'https://outlook.live.com' || !location.pathname.startsWith('/mail/')) "
              "throw Error('not outlook');"
              "if (document.readyState === 'loading') await new Promise(r=>document.addEventListener('DOMContentLoaded',r,{once:true}));"
              f"return ({fn})(...{json.dumps(args)})" + "})()")
    result = browser.call("Runtime.evaluate", session=session, expression=script, contextId=context, returnByValue=True,
                          awaitPromise=True, timeout=26000)
    if result.get("exceptionDetails"):
        raise ChromeError("Outlook 页面暂时无法读取，请检查登录状态或刷新网页")
    value = result["result"].get("value")
    if temporary and args and args[0] == "download" and isinstance(value, dict) and "size" in value:
        return {**value, "raw": _blob(browser, session, context, value["size"])}
    return value


def _blob(browser, session, context, size):
    """只读临时页隔离世界内由 Outlook 生成的原信，不接触用户的下载目录。"""
    if type(size) is not int or not 0 < size <= 30_000_000:
        raise ChromeError("Outlook 原信过大或为空")
    parts = []
    for start in range(0, size, 750_000):
        end = min(size, start + 750_000)
        expression = ("new Promise((resolve,reject)=>{const r=new FileReader();"
                      "r.onload=()=>resolve(r.result.split(',')[1]);r.onerror=reject;"
                      f"r.readAsDataURL(globalThis.__meEml.slice({start},{end}))" + "})")
        result = browser.call("Runtime.evaluate", session=session, expression=expression, contextId=context,
                              returnByValue=True, awaitPromise=True, timeout=5000)
        encoded = result.get("result", {}).get("value")
        if not isinstance(encoded, str) or len(encoded) > 1_000_000:
            raise ChromeError("Outlook 原信分段读取失败")
        part = base64.b64decode(encoded, validate=True)
        if len(part) != end - start:
            raise ChromeError("Outlook 原信不完整")
        parts.append(part)
    return b"".join(parts)


def _execute(browser, fn, args, url):
    target = browser.call("Target.createTarget", url=url, background=True)["targetId"] if url else _existing(browser)
    try:
        session = browser.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        try:
            if url:  # 后台标签不渲染虚拟列表。只让临时页渲染，保持用户当前标签和焦点不动。
                browser.call("Emulation.setFocusEmulationEnabled", session=session, enabled=True)
            return _evaluate(browser, session, fn, args, bool(url))
        finally:
            browser.call("Target.detachFromTarget", sessionId=session)
    finally:
        if url:
            browser.call("Target.closeTarget", targetId=target)


def run(fn: str, *args, url: str = ""):
    """只接受代码中固定的函数，网页数据始终作为 JSON 参数传入，不对网页 API 暴露执行能力。"""
    if url and not _outlook(url):
        raise ChromeError("只允许在 Outlook 邮件网页上操作")
    with _lock:
        if not _browser:
            raise ChromeError(RECONNECT)
        try:
            return _execute(_browser, fn, args, url)
        except (cdp.CDPError, OSError, ValueError, KeyError, TypeError, AttributeError):
            disconnect()
            raise ChromeError(RECONNECT) from None
