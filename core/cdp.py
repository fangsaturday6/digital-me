"""直接和专用 Chrome 窗口说话（CDP）：开标签、跳网址、跑一段页面脚本。只用标准库。"""
import base64
import json
import os
import socket
import struct
import time
import urllib.request
from urllib.parse import quote, urlsplit


class CDPError(RuntimeError):
    pass


def _http(port, path, method="GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as r:
        return r.read()


def activate(port):
    """优先显示已有的标签。Chrome 还在但窗口全关了，才新开空白页。"""
    targets = json.loads(_http(port, "/json/list"))
    if not isinstance(targets, list):
        raise CDPError("浏览器标签列表无效")
    for t in targets:
        if isinstance(t, dict) and t.get("type") == "page":
            ident = t.get("id")
            if not isinstance(ident, str) or not ident.isalnum():
                raise CDPError("浏览器标签无效")
            _http(port, "/json/activate/" + ident)
            return
    _http(port, "/json/new?" + quote("about:blank"), "PUT")


class Tab:
    """一个新标签；用完 close()。"""

    def __init__(self, port):
        self.port = port
        t = json.loads(_http(port, "/json/new?" + quote("about:blank"), "PUT"))
        self.id, u = t["id"], urlsplit(t["webSocketDebuggerUrl"])
        self.n, self.buf = 0, b""
        self.sock = socket.create_connection(("127.0.0.1", u.port or port), timeout=15)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {u.path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buf:
            self._more()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0] + b" ":
            raise CDPError("浏览器没接上")

    def _more(self):
        b = self.sock.recv(65536)
        if not b:
            raise CDPError("浏览器断开了")
        self.buf += b

    def _take(self, n):
        while len(self.buf) < n:
            self._more()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send(self, op, data):
        n, mask = len(data), os.urandom(4)
        head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536
                                     else bytes([0x80 | 127]) + struct.pack(">Q", n))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _recv(self):
        out = b""
        while True:
            a, b = self._take(2)
            n = b & 0x7F
            n = struct.unpack(">H", self._take(2))[0] if n == 126 else struct.unpack(">Q", self._take(8))[0] if n == 127 else n
            data, op = self._take(n), a & 0x0F
            if op == 8:
                raise CDPError("浏览器断开了")
            if op == 9:
                self._send(10, data)
                continue
            if op == 10:
                continue
            out += data
            if a & 0x80:
                return out

    def call(self, method, **params):
        self.n += 1
        self._send(1, json.dumps({"id": self.n, "method": method, "params": params}).encode())
        while True:
            m = json.loads(self._recv())
            if m.get("id") == self.n:
                if m.get("error"):
                    raise CDPError(f"{method} 没成")      # 不带原文：参数里可能有密码
                return m["result"]

    def js(self, fn, *args):
        """跑一个函数，参数按 JSON 传进去；返回它的结果。页面正在跳转时会失败，抛 CDPError。"""
        r = self.call("Runtime.evaluate", expression=f"({fn})(...{json.dumps(list(args))})", returnByValue=True, awaitPromise=True)
        if r.get("exceptionDetails"):
            raise CDPError("页面脚本出错")
        return r["result"].get("value")

    def wait(self, fn, *args, timeout=15):
        """等到 fn 返回真值；到点返回最后一次的值。"""
        end, v = time.time() + timeout, None
        while time.time() < end:
            try:
                v = self.js(fn, *args)
            except CDPError:
                v = None
            if v:
                return v
            time.sleep(0.3)
        return v

    def close(self):
        try:
            _http(self.port, f"/json/close/{self.id}")
        except OSError:
            pass
        self.sock.close()
