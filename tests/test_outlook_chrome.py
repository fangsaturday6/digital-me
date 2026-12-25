"""仅模拟本机 Chrome WebSocket，不打开或控制真实浏览器。"""
import base64
import hashlib
import json
import struct

import pytest

from core import outlook_chrome as chrome

INBOX = "https://outlook.live.com/mail/0/inbox"
SENT = "https://outlook.live.com/mail/0/sentitems"
PATH = "/devtools/browser/12345678-0123-1234-1234-123456789abc"


class Socket:
    def __init__(self):
        self.buf = b""
        self.frames = []
        self.closed = self.refuse = self.dropped = False
        self.targets = [{"type": "page", "targetId": "evil", "url": "https://outlook.live.com.evil/mail/"},
                        {"type": "page", "targetId": "other", "url": SENT},
                        {"type": "page", "targetId": "original", "url": INBOX}]
        self.page = INBOX
        self.bad = ""

    def close(self):
        self.closed = True

    def settimeout(self, value):
        assert value > 0

    def recv(self, size):
        result, self.buf = self.buf[:size], self.buf[size:]
        return b"" if self.dropped else result

    def queue(self, data):
        payload = json.dumps(data).encode()
        n = len(payload)
        self.buf += b"\x81" + (bytes([n]) if n < 126 else b"\x7e" + struct.pack(">H", n)) + payload

    def sendall(self, data):
        if data.startswith(b"GET "):
            assert data.startswith(f"GET {PATH} HTTP/1.1\r\n".encode())
            key = data.split(b"Sec-WebSocket-Key: ")[1].split(b"\r\n")[0]
            accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            self.buf = b"HTTP/1.1 403 Forbidden\r\n\r\n" if self.refuse else (
                b"HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            return
        if data.startswith(b"\x88"):
            return
        n = data[1] & 127
        offset = 2 if n < 126 else 4 if n == 126 else 10
        mask, body = data[offset:offset+4], data[offset+4:]
        frame = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(body)))
        self.frames.append(frame)
        method = frame["method"]
        result = {
            "Target.getTargets": {"targetInfos": self.targets},
            "Target.attachToTarget": {"sessionId": "sid"},
            "Target.createTarget": {"targetId": "temp"},
            "Target.closeTarget": {"success": True},
            "Target.detachFromTarget": {},
            "Page.getFrameTree": {"frameTree": {"frame": {"id": "root", "url": self.page}}},
            "Page.createIsolatedWorld": {"executionContextId": 4},
            "Emulation.setFocusEmulationEnabled": {},
            "Runtime.evaluate": {"result": {"value": {"mail": 2}}},
            "Browser.getVersion": {"product": "Chrome/150.0"},
        }[method]
        self.queue({"method": "Target.attachedToTarget", "params": {}})
        if method == self.bad:
            self.queue({"id": frame["id"], "error": {"message": "private data"}})
        else:
            self.queue({"id": frame["id"], "result": result})

    def calls(self, method):
        return [f for f in self.frames if f["method"] == method]


@pytest.fixture
def browser(monkeypatch, tmp_path):
    path = tmp_path / "DevToolsActivePort"
    path.write_text("51855\n" + PATH)
    sock, connections = Socket(), []

    def connect(addr, timeout):
        assert addr == ("127.0.0.1", 51855) and timeout > 0
        connections.append(addr)
        return sock

    monkeypatch.setattr(chrome, "PORT_FILE", path)
    monkeypatch.setattr(chrome.socket, "create_connection", connect)
    yield sock, path, connections
    chrome.disconnect()


def test_existing_inbox_is_never_closed(browser):
    sock, _, connections = browser
    assert not chrome.connected()
    chrome.connect()
    chrome.connect()
    assert chrome.connected() and len(connections) == 1
    assert chrome.run("a => a", "quote'\n") == {"mail": 2}
    assert sock.calls("Target.attachToTarget")[0]["params"] == {"targetId": "original", "flatten": True}
    frame = sock.calls("Runtime.evaluate")[0]
    assert frame["sessionId"] == "sid" and frame["params"]["contextId"] == 4
    assert "outlook.live.com" in frame["params"]["expression"]
    assert sock.calls("Target.detachFromTarget") and not sock.calls("Target.closeTarget")
    chrome.disconnect()
    chrome.disconnect()
    assert not chrome.connected() and sock.closed


def test_temp_target_only(browser):
    sock, _, _ = browser
    chrome.connect()
    sock.page = SENT
    assert chrome.run("() => 2", url=SENT) == {"mail": 2}
    assert sock.calls("Target.createTarget")[0]["params"] == {"url": SENT, "background": True}
    assert sock.calls("Target.closeTarget")[0]["params"] == {"targetId": "temp"}
    assert not sock.closed
    assert sock.calls("Emulation.setFocusEmulationEnabled")[0]["sessionId"] == "sid"


@pytest.mark.parametrize("bad", ["Target.attachToTarget", "Page.createIsolatedWorld", "Runtime.evaluate"])
def test_temp_cleanup_after_error(browser, bad):
    sock, _, _ = browser
    chrome.connect()
    sock.page, sock.bad = SENT, bad
    with pytest.raises(chrome.ChromeError) as e:
        chrome.run("() => 2", url=SENT)
    assert "private data" not in str(e.value)
    assert sock.calls("Target.closeTarget")[0]["params"] == {"targetId": "temp"}
    assert chrome.connected()


def test_connection_never_attempted_automatically(browser):
    sock, _, connections = browser
    with pytest.raises(chrome.ChromeError):
        chrome.run("() => 2")
    assert not connections
    chrome.connect()
    sock.dropped = True
    for _ in range(2):
        with pytest.raises(chrome.ChromeError):
            chrome.run("() => 2")
        assert not chrome.connected() and sock.closed
    assert len(connections) == 1


def test_refused(browser):
    sock, _, connections = browser
    sock.refuse = True
    with pytest.raises(chrome.ChromeError):
        chrome.connect()
    assert not chrome.connected() and sock.closed and len(connections) == 1


@pytest.mark.parametrize("url", ["http://outlook.live.com/mail/0", "https://outlook.live.com.evil/mail/",
                                 "https://outlook.live.com@evil.example/mail/",
                                 "https://outlook.live.com/settings", "https://outlook.live.com/mail/../settings",
                                 "https://outlook.live.com/mail/0/\nabout:blank"])
def test_unsafe_url(browser, url):
    sock, _, _ = browser
    chrome.connect()
    with pytest.raises(chrome.ChromeError):
        chrome.run("() => 2", url=url)
    assert not sock.calls("Target.createTarget")


@pytest.mark.parametrize("data", [None, "1\n/x", "65536\n" + PATH, "9999\n/devtools/browser/evil?local", "51855"])
def test_bad_port_file(browser, data):
    _, path, connections = browser
    if data is None:
        path.unlink()
    else:
        path.write_text(data)
    with pytest.raises(chrome.ChromeError):
        chrome.connect()
    assert not connections


def test_missing_tab_and_redirect(browser):
    sock, _, _ = browser
    chrome.connect()
    sock.page = "https://example.org/mail/"
    with pytest.raises(chrome.ChromeError):
        chrome.run("() => 2")
    sock.targets = []
    with pytest.raises(chrome.ChromeError):
        chrome.run("() => 2")
    assert not sock.calls("Runtime.evaluate") and not sock.calls("Target.closeTarget")


def test_explicit_reconnect_after_browser_was_closed(browser, monkeypatch):
    first, _, connections = browser
    chrome.connect()
    first.dropped = True
    second = Socket()

    def replacement(addr, timeout):
        connections.append(addr)
        return second

    monkeypatch.setattr(chrome.socket, "create_connection", replacement)
    chrome.connect()
    assert first.closed and chrome.connected() and len(connections) == 2
    assert chrome.run("() => 2") == {"mail": 2}


def test_page_script_error_is_redacted(browser, monkeypatch):
    _, _, _ = browser
    chrome.connect()
    call = chrome._Browser.call

    def failed(self, method, **kwargs):
        if method == "Runtime.evaluate":
            return {"exceptionDetails": {"text": "private data"}}
        return call(self, method, **kwargs)

    monkeypatch.setattr(chrome._Browser, "call", failed)
    with pytest.raises(chrome.ChromeError) as error:
        chrome.run("() => 2")
    assert "private data" not in str(error.value) and chrome.connected()


def test_wait_for_blank_page(browser, monkeypatch):
    sock, _, _ = browser
    chrome.connect()
    sock.page = "about:blank"
    monkeypatch.setattr(chrome.time, "sleep", lambda _: setattr(sock, "page", SENT))
    assert chrome.run("() => 2", url=SENT) == {"mail": 2}
    assert len(sock.calls("Page.getFrameTree")) == 2


def test_download_reads_only_bounded_blob_in_isolated_world(browser, monkeypatch):
    chrome.connect()
    old = chrome._Browser.call

    def respond(self, method, **kw):
        if method != "Runtime.evaluate":
            return old(self, method, **kw)
        assert kw["contextId"] == 4
        value = "RU1M" if "FileReader" in kw["expression"] else {"size": 3, "address": "person@example.org"}
        return {"result": {"value": value}}
    monkeypatch.setattr(chrome._Browser, "call", respond)
    assert chrome.run("() => 1", "download", url=INBOX)["raw"] == b"EML"
    assert browser[0].calls("Target.closeTarget")
