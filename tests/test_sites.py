import json
import stat
from pathlib import Path

import pytest

from core import cdp, settings, sites

A = {"name": "测试站", "url": "https://sso.a.test/login", "username": "zs", "password": "p-秘密-1"}


@pytest.fixture
def on(cfg):
    settings.update(cfg, browser=True)
    assert sites.save(cfg, A)["ok"]
    return cfg


class Tab:
    """假的浏览器标签：pages 是依次看到的页面。"""
    pages, filled, closed = [], [], 0

    def __init__(self, port):
        self.i = 0

    def call(self, method, **k):
        assert k["url"] == A["url"]

    def wait(self, fn, *a, timeout=0):
        p = type(self).pages[min(self.i, len(type(self).pages) - 1)]
        self.i += 1
        if isinstance(p, Exception):
            raise p
        return p

    def js(self, fn, *a):
        type(self).filled.append((fn, a))
        return "done"

    def close(self):
        type(self).closed += 1


def run(cfg, monkeypatch, *pages, q="测试站"):
    monkeypatch.setattr(sites.time, "sleep", lambda s: None)
    t = iter(range(0, 10000, 2))
    monkeypatch.setattr(sites.time, "time", lambda: next(t))
    T = type("T", (Tab,), {"pages": list(pages), "filled": [], "closed": 0})
    return sites.login(cfg, q, tab_cls=T, ensure=lambda: True), T


def page(host="sso.a.test", pw=1, code=False, proto="https:"):
    return {"host": host, "pw": pw, "code": code, "proto": proto}


def test_saved_private_and_never_shown(on):
    f = sites.path(on)
    assert stat.S_IMODE(f.stat().st_mode) == 0o600 and A["password"] in f.read_text(encoding="utf-8")
    assert A["password"] not in json.dumps(sites.to_json(on), ensure_ascii=False)
    sid = sites.load(on)[0]["id"]
    assert sites.save(on, {**A, "password": "", "username": "ls"}, sid)["ok"] and sites.load(on)[0]["password"] == A["password"]
    assert sites.save(on, {**A, "password": "", "url": "https://evil.test/login"}, sid)["field"] == "password"      # 换网站不许带走旧密码
    assert sites.save(on, A)["field"] == "name" and sites.save(on, {**A, "name": "x", "url": "file:///etc/passwd"})["field"] == "url"


def test_keys_dir_is_denied_to_model():
    from core import perms
    real = str(Path.home() / ".config" / "me" / "x.sites.json")
    assert perms.secret(real) and perms._path_hit(perms.default_deny(), "Read", real)


def test_login_ok(on, monkeypatch):
    r, T = run(on, monkeypatch, page(), page(pw=0), page(pw=0))
    assert r["ok"] and A["password"] not in r["text"] and T.closed == 1
    assert T.filled[0][1] == ("sso.a.test", "zs", A["password"]) and not sites.to_json(on)["list"][0]["error"]


def test_already_logged_in(on, monkeypatch):
    r, T = run(on, monkeypatch, page(pw=0))
    assert r["ok"] and T.filled == []


@pytest.mark.parametrize("p,word", [(page(host="sso.a.test.evil.test"), "别的网站"), (page(host="evil-a.test"), "别的网站"), (page(proto="http:"), "别的网站"),
                                    (page(host="evil.test", pw=0), "别的网站"), (page(code=True), "验证码"), (page(pw=0, code=True), "验证码"), (None, "没打开")])
def test_never_fills(on, monkeypatch, p, word):
    r, T = run(on, monkeypatch, p)
    assert not r["ok"] and word in r["text"] and T.filled == [] and T.closed == 1


def test_wrong_password_clears_box(on, monkeypatch):
    r, T = run(on, monkeypatch, page())
    assert not r["ok"] and "可能不对" in r["text"] and T.filled[-1][0] == sites.CLEAR
    assert "可能不对" in sites.to_json(on)["list"][0]["error"]


def test_error_never_leaks_password(on, monkeypatch, capsys):
    r, T = run(on, monkeypatch, cdp.CDPError(A["password"]))
    assert not r["ok"] and A["password"] not in r["text"] + capsys.readouterr().out and T.closed == 1


def test_who_can_and_which_site(on, monkeypatch):
    assert sites.find(on, "sso.a.test")["name"] == "测试站" and sites.find(on, "https://sso.a.test/x")["name"] == "测试站"
    assert sites.find(on, "a.test") is None and sites.find(on, "evil-sso.a.test") is None and sites.find(on, "") is None
    assert "测试站" in sites.login(on, "没有的")["text"]
    settings.update(on, browser=False)
    assert not sites.login(on, "测试站")["ok"]
    settings.update(on, browser=True)
    on.guest = True
    assert not sites.login(on, "测试站")["ok"]
