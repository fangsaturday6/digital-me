import http.client
import json
import threading

from core import account, config, humans, onboard, oslib, settings, start

ME = {"user_info": {"work_code": "E900", "name": "张三", "qw_id": "zs"}}


def _me(cfg, method, data, key=None, timeout=0):
    return ME


def test_create_first_person(tmp_path, monkeypatch):
    monkeypatch.setattr(onboard, "_taken", lambda p: False)
    r = start.create(tmp_path, "k" * 20, _me)
    assert r["ok"] and r["user"] == "e900"
    cfg = config.load("e900", root=tmp_path)
    assert cfg.me == "张三" and not cfg.guest and "zs" in cfg.wecom["me_ids"] and config.creds(cfg)["BFF_KEY"] == "k" * 20
    assert settings.load(cfg)["setup"] == "engine" and account.to_json(cfg)["bff"]["ok"]
    assert "k" * 20 not in (cfg.home / "config.toml").read_text(encoding="utf-8")


def test_create_rejects(tmp_path):
    def down(*a, **k):
        raise OSError("http://内网地址")
    assert "格式" in start.create(tmp_path, "短", _me)["error"]
    r = start.create(tmp_path, "k" * 20, down)
    assert not r["ok"] and "内网地址" not in r["error"] and not (tmp_path / "users").exists()
    assert not start.create(tmp_path, "k" * 20, lambda *a, **k: {"user_info": {"work_code": "../x", "name": "张三"}})["ok"]


def _req(port, method, path, body=None, **h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request(method, path, json.dumps(body) if body is not None else None, {"Content-Type": "application/json", **h})
    r = c.getresponse()
    return r.status, r.read().decode()


def test_setup_page(tmp_path, monkeypatch):
    monkeypatch.setattr(onboard, "_taken", lambda p: False)
    srv = start.setup_server(tmp_path, 0, _me)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert 'id="setup-key"' in _req(port, "GET", "/")[1]
        assert _req(port, "POST", "/api/setup", {"key": "k" * 20}, Origin="https://evil.test")[0] == 403
        assert _req(port, "GET", "/", Host="evil.test")[0] == 403
        assert _req(port, "POST", "/api/setup", {})[0] == 400 and not srv.made.is_set()
        assert json.loads(_req(port, "POST", "/api/setup", {"key": "k" * 20})[1])["ok"] and srv.made.wait(3)
    finally:
        srv.shutdown()
        srv.server_close()


class P:
    def __init__(self):
        self.code, self.killed = None, False

    def poll(self):
        return self.code

    def terminate(self):
        self.killed = True


def test_keeper(tmp_path, monkeypatch):
    monkeypatch.setattr(onboard, "_taken", lambda p: False)
    start.create(tmp_path, "k" * 20, _me)
    got = []
    k = start.Keeper(tmp_path, spawn_fn=lambda c: got.append(P()) or got[-1], state=lambda c: None)
    k.step(100)
    k.step(200)
    assert len(got) == 1
    got[0].code = 1                       # 崩了：再起，但不连着猛起
    k.step(300)
    got[1].code = 1
    k.step(302)
    assert len(got) == 2
    k.step(310)
    assert len(got) == 3
    settings.update(humans.get("e900", tmp_path), disabled=True)
    k.step(320)
    assert got[2].killed and not k.procs
    k2 = start.Keeper(tmp_path, spawn_fn=lambda c: got.append(P()), state=lambda c: {"user": c.user})
    settings.update(humans.get("e900", tmp_path), disabled=False)
    k2.step(400)
    assert len(got) == 3                  # 别处已经起着的不重复起


def test_windows_paths():
    assert oslib.posix("C:\\Users\\zs\\.ssh\\id", win=True) == "/c/Users/zs/.ssh/id" and oslib.native("/c/Users/zs", win=True) == "C:\\Users\\zs"
    assert oslib.posix("/Users/zs", win=False) == "/Users/zs" and oslib.native("/c/Users", win=False) == "/c/Users"


def test_lock(tmp_path):
    import os

    import pytest
    a, b = (os.open(tmp_path / "l", os.O_CREAT | os.O_RDWR) for _ in range(2))
    oslib.lock(a)
    with pytest.raises(BlockingIOError):
        oslib.lock(b, wait=False)
    os.close(a)
    oslib.lock(b, wait=False)
    os.close(b)
