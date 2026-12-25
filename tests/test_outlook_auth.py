import base64
import hashlib
import json
import threading
import urllib.error
from urllib.parse import parse_qs, urlsplit

import pytest

from core import outlook_auth as auth
from core import web
from tests import test_mail
from tests.test_mail import conn_with
from tests.test_web import call

mcfg = test_mail.mcfg
CID = "10000000-0000-4000-8000-000000000001"
ADDR = "alice@outlook.test"
API = "/api/settings/outlook"


@pytest.fixture
def server(mcfg, con):
    app = web.App(mcfg, {"mail": conn_with(mcfg)}, None)
    with web.make_server(app, 0) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{srv.server_port}"
        srv.shutdown()


@pytest.fixture
def remote(monkeypatch):
    requests = []

    def exchange(url, data=None, token="", *, sending=False):
        requests.append((url, data, token))
        if url.endswith("/token"):
            return {"access_token": "test-access", "refresh_token": "test-refresh", "expires_in": 3600,
                    "scope": "Mail.Read Mail.Send User.Read"}
        if url.endswith("sendMail"):
            assert sending
            return {}
        return {"mail": ADDR, "id": "alice-id"}
    monkeypatch.setattr(auth, "_request", exchange)
    return requests


def begin(server):
    status, obj = call(server, API + "/login", {"client_id": CID})
    assert status == 200 and obj["ok"]
    return parse_qs(urlsplit(obj["url"]).query)


def test_login_and_pause_refresh_disconnect(mcfg, server, remote):
    old = call(server, "/api/settings/mail")
    assert not call(server, "/api/settings")[1]["sections"]["account"]["outlook"]["connected"]
    assert call(server, API+"/login", {"client_id": "bad"})[0] == 400
    assert call(server, API+"/login", {"client_id": CID}, "https://example.org")[0] == 403
    qs = begin(server)
    assert qs["redirect_uri"] == [server.replace("127.0.0.1", "localhost") + "/outlook/callback"]
    assert qs["code_challenge_method"] == ["S256"] and "offline_access" in qs["scope"][0]
    assert call(server, API)[1]["pending"]
    cb = "/outlook/callback?code=test-code&state="
    assert "失效" in call(server, cb+"wrong")[1] and not remote
    state = qs["state"][0]
    assert "成功" in call(server, cb+state)[1]
    assert "失效" in call(server, cb+state)[1] and len(remote) == 2
    digest = hashlib.sha256(remote[0][1]["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == qs["code_challenge"][0]
    status = call(server, API)[1]
    assert status["connected"] and status["enabled"] and status["address"] == ADDR
    assert "test-" not in json.dumps(status)
    path = auth._path(mcfg)
    assert path.stat().st_mode & 0o777 == 0o600
    assert "test-access" not in path.read_text()
    auth.graph(mcfg, ADDR, "/me/mailFolders/inbox/messages")
    assert remote[-1][2] == "test-access"
    auth._cache.clear()
    auth.send(mcfg, ADDR, b"mime")
    assert remote[-2][1]["refresh_token"] == "test-refresh"
    assert remote[-1][1] == base64.b64encode(b"mime")
    assert call(server, API+"/enable", {"enabled": 1})[0] == 400
    assert call(server, API+"/enable", {"enabled": False})[0] == 200
    with pytest.raises(auth.OutlookError):
        auth.send(mcfg, ADDR, b"blocked")
    assert call(server, API+"/enable", {"enabled": True})[0] == 200
    with pytest.raises(auth.OutlookError):
        auth.send(mcfg, "other@outlook.test", b"blocked")
    assert call(server, API+"/disconnect", {})[0] == 200
    assert not call(server, API)[1]["connected"] and "test-refresh" not in path.read_text()
    assert call(server, "/api/settings/mail") == old


def test_cancel_expire_and_disabled(mcfg, server, remote, monkeypatch):
    state = begin(server)["state"][0]
    call(server, "/outlook/callback?error=access_denied&state=" + state)
    assert not remote and "取消" in call(server, API)[1]["error"]
    begin(server)
    monkeypatch.setattr(auth.time, "monotonic", lambda: 1e15)
    assert not auth.status(mcfg)["pending"]
    assert call(server, API+"/enable", {"enabled": True})[0] == 400
    assert call(server, API+"/disconnect", {})[0] == 200
    mcfg.guest = True
    assert call(server, API+"/login", {"client_id": CID})[0] in (400, 404)


def test_no_untrusted_hosts_or_bad_tokens(cfg, remote):
    for path in ("https://example.org/me/a", "//example.org/me/a", "/me/../users", "/me/a\nb"):
        with pytest.raises(auth.OutlookError):
            auth.graph(cfg, ADDR, path)
    assert not remote


def test_http_errors_safe(monkeypatch):
    def fail(*a, **kw):
        raise urllib.error.HTTPError("https://example.org", 401, "secret", {}, None)
    monkeypatch.setattr(auth, "_open", fail)
    with pytest.raises(auth.OutlookError) as err:
        auth._request(auth.GRAPH + "/me/sendMail", b"a", "test-access", sending=True)
    assert "secret" not in str(err.value) and not err.value.unknown

    def timeout(*a, **kw):
        raise TimeoutError("secret")
    monkeypatch.setattr(auth, "_open", timeout)
    with pytest.raises(auth.OutlookError) as err:
        auth._request(auth.GRAPH + "/me/sendMail", b"a", "test-access", sending=True)
    assert err.value.unknown and "secret" not in str(err.value)


def test_corporate_recipient_still_requires_approval(cfg, con):
    from core import talk, tools
    con.execute("insert into items(id,kind,source,conv,status) values('o1','todo','mail','o:1234567890abcdef:abc','open')")
    con.commit()
    result = talk.Manager(cfg, {})._decide({"item_id":"o1", "mail_domain":"corp.test"},
                                           tools.PREFIX + "send", {"to":"boss@corp.test"})
    assert result[0] == "ask" and "Outlook" in result[1]


def test_http_real_request_shape(monkeypatch):
    import io
    from urllib.request import HTTPSHandler

    from core.http import SSL_CTX
    assert any(isinstance(h, HTTPSHandler) and h._context is SSL_CTX for h in auth._open.__self__.handlers)
    calls = []

    def fake_open(req, timeout):
        calls.append(req)
        response = io.BytesIO(b'{"value": []}')
        response.status = 202
        return response

    monkeypatch.setattr(auth, "_open", fake_open)
    assert auth._request(auth.GRAPH + "/me/messages", token="mock") == {"value": []}
    assert calls[-1].get_header("Authorization") == "Bearer mock"
    auth._request(auth.LOGIN + "/token", {"code": "a+b"})
    assert calls[-1].data == b"code=a%2Bb"
    auth._request(auth.GRAPH + "/me/sendMail", b"base64", "mock", sending=True)
    assert calls[-1].get_header("Content-type") == "text/plain" and calls[-1].data == b"base64"


def test_failed_reconnect_preserves_old_account_and_secret(mcfg, remote, monkeypatch):
    def login():
        url = auth.change(mcfg, "login", {"client_id": CID}, 8766)["url"]
        state = parse_qs(urlsplit(url).query)["state"][0]
        return auth.callback(mcfg, f"state={state}&code=test-code")
    assert "成功" in login()
    before = auth._path(mcfg).read_bytes()
    monkeypatch.setattr(auth, "_request", lambda *a, **kw: {"access_token": "new", "expires_in": 3600,
                                                            "refresh_token": "new", "mail": "another@me.test"})
    assert "不一致" in login()
    assert auth._path(mcfg).read_bytes() == before
    assert auth.status(mcfg)["address"] == ADDR
    monkeypatch.setattr(auth, "_request", lambda *a, **kw: {})
    assert "未返回" in login()
    assert auth._path(mcfg).read_bytes() == before


def test_missing_permission_is_not_accepted(monkeypatch):
    monkeypatch.setattr(auth, "_request", lambda *a, **kw: {"access_token": "mock", "expires_in": 3600,
                                                            "refresh_token": "mock", "scope": "User.Read"})
    with pytest.raises(auth.OutlookError, match="邮件权限"):
        auth._exchange({})


def test_settings_to_inbox_to_confirmed_graph_reply(mcfg, server, con, monkeypatch, remote):
    import email
    import email.policy
    from email.utils import parseaddr

    from tests.test_outlook_sync import NOW, addr, msg

    state = begin(server)["state"][0]
    assert "成功" in call(server, "/outlook/callback?state=" + state + "&code=test-code")[1]
    transport = auth._request

    def receive(url, data=None, token="", *, sending=False):
        if "/mailFolders/" in url:
            assert token == "test-access"
            inbox = [msg(toRecipients=[addr("Alice", ADDR)])] if "/inbox/" in url else []
            return {"value": inbox}
        return transport(url, data, token, sending=sending)

    monkeypatch.setattr(auth, "_request", receive)
    c = conn_with(mcfg)
    assert not c.pull(con, NOW, lambda *_: None)
    test_mail.sorted_by_run(mcfg, con, c, NOW)
    reply = next(i for i in call(server, "/api/items")[1]["items"] if i["kind"] == "reply")
    assert len(remote) == 2 and reply["where"] == "Outlook · li@example.com"
    result = call(server, f"/api/items/{reply['id']}/send", {"text": "可以"})[1]
    assert result["ok"] and len(remote) == 3
    url, data, token = remote[-1]
    assert url == auth.GRAPH + "/me/sendMail" and token == "test-access"
    mime = email.message_from_bytes(base64.b64decode(data), policy=email.policy.default)
    assert parseaddr(mime["From"])[1] == ADDR and mime["In-Reply-To"] == "<first@example.com>"
