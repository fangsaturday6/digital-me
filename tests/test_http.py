import io

import pytest

from core import http


class Resp(io.BytesIO):
    def __init__(self, data, length=None):
        super().__init__(data)
        self.headers = {} if length is None else {"Content-Length": str(length)}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_http_bytes_returns_body(monkeypatch):
    monkeypatch.setattr(http.urllib.request, "urlopen", lambda req, timeout, context: Resp(b"abc"))
    assert http.http_bytes("https://x.test/a") == b"abc"


def test_http_bytes_over_limit_raises(monkeypatch):
    monkeypatch.setattr(http.urllib.request, "urlopen", lambda req, timeout, context: Resp(b"x" * 11))
    with pytest.raises(ValueError):
        http.http_bytes("https://x.test/a", max_bytes=10)
    assert http.http_bytes("https://x.test/a", max_bytes=11) == b"x" * 11


def test_http_bytes_declared_length_over_limit_raises(monkeypatch):
    monkeypatch.setattr(http.urllib.request, "urlopen", lambda req, timeout, context: Resp(b"x", length=999))
    with pytest.raises(ValueError):
        http.http_bytes("https://x.test/a", max_bytes=10)


def test_redirect_outside_allowlist_rejected():
    h = http._AllowRedirect(lambda u: u.startswith("https://ok.test/"))
    req = http.urllib.request.Request("https://ok.test/a")
    with pytest.raises(ValueError):
        h.redirect_request(req, None, 302, "Found", {}, "https://evil.test/x")
    assert h.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "https://ok.test/b") is not None


def test_http_bytes_with_allow_uses_checking_opener(monkeypatch):
    seen = {}

    class Opener:
        def open(self, req, timeout):
            seen["url"] = req.full_url
            return Resp(b"abc")

    def build(*handlers):
        seen["handlers"] = handlers
        return Opener()

    monkeypatch.setattr(http.urllib.request, "build_opener", build)
    assert http.http_bytes("https://ok.test/a", allow=lambda u: True) == b"abc"
    assert any(isinstance(h, http._AllowRedirect) for h in seen["handlers"])


def test_http_bytes_refuses_start_url_not_allowed():
    with pytest.raises(ValueError):
        http.http_bytes("https://evil.test/a", allow=lambda u: False)
