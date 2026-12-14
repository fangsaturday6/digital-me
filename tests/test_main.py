"""命令行：init / observe / bootstrap / publish-card。根目录一律换成临时目录，不碰真实的 users/ 和 shared/。"""
import json
import os
import time

import pytest

from core import __main__ as cli
from core import config, onboard, pipeline, store
from core.connectors import wecom as wecom_mod


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    monkeypatch.setattr(config, "ROOT", r)
    monkeypatch.setattr(config, "SHARED", r / "shared")
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def no_net(*a, **k):
        raise AssertionError("测试里不许联网")
    monkeypatch.setattr(wecom_mod, "http_text", no_net)
    monkeypatch.setattr(cli.llm, "run_claude", no_net)
    return r


def run(capsys, *argv):
    cli.main(list(argv))
    return capsys.readouterr().out


def make_user(root, tmp_path):
    env = tmp_path / "c.env"
    env.write_text("BFF_KEY=bff-test\n", encoding="utf-8")
    assert onboard.init(root, "alice", "爱丽丝", creds_files=(str(env),))["ok"]
    return config.load("alice", root=root)


def test_init_command(root, capsys):
    out = run(capsys, "--user", "alice", "init", "--me", "爱丽丝", "--at", "@爱丽丝", "--at", "@丽丝", "--creds", "~/a.env")
    assert json.loads(out) == {"ok": True, "port": 8766, "home": "users/alice"}
    cfg = config.load("alice", root=root)
    assert cfg.at_me == ("@爱丽丝", "@丽丝") and cfg.creds_files == ["~/a.env"]
    out = run(capsys, "--user", "bob", "init", "--me", "鲍勃")
    assert json.loads(out)["port"] >= 8767


def test_init_requires_me(root):
    with pytest.raises(SystemExit):
        cli.main(["--user", "alice", "init"])


def test_observe_command(root, tmp_path, capsys, monkeypatch):
    cfg = make_user(root, tmp_path)
    calls = []

    def fake_http(method, url, headers, body=None, timeout=30):
        calls.append(body["args"])
        return json.dumps({"data": {"result": {"data": {"chat_records": []}}}})
    monkeypatch.setattr(wecom_mod, "http_text", fake_http)
    out = run(capsys, "--user", "alice", "observe", "--days", "1")
    res = json.loads(out.strip().splitlines()[-1])
    assert res["windows"] == 4 and res["errors"] == [] and len(calls) == 4 * 4    # 4 个窗口 × 4 个会话存档
    con = store.connect(cfg.db_path)
    store.meta_set(con, "observe:failed", json.dumps([[1, 2]]))
    con.commit()
    res = json.loads(run(capsys, "--user", "alice", "observe", "--retry").strip().splitlines()[-1])
    assert res["windows"] == 1 and json.loads(store.meta_get(con, "observe:failed")) == []


def test_observe_and_bootstrap_share_pull_lock(root, tmp_path, capsys):
    cfg = make_user(root, tmp_path)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    fd = pipeline._lock(cfg.data_dir / "pull.lock")
    try:
        assert "稍后再试" in run(capsys, "--user", "alice", "observe")
        assert "稍后再试" in run(capsys, "--user", "alice", "bootstrap")
    finally:
        os.close(fd)


def test_bootstrap_command(root, tmp_path, capsys, monkeypatch):
    make_user(root, tmp_path)
    seen = []
    monkeypatch.setattr(cli.onboard, "bootstrap", lambda con, cfg, llm, now, log: seen.append(cfg.user) or
                        {"profile": True, "cards": 0, "inherit": 0})
    assert json.loads(run(capsys, "--user", "alice", "bootstrap").strip().splitlines()[-1])["profile"] is True
    assert seen == ["alice"]


def test_publish_card_command(root, tmp_path, capsys):
    cfg = make_user(root, tmp_path)
    (cfg.cards_dir / "sys-howto.md").write_text(
        "---\nname: sys-howto\ntitle: 系统怎么用\nlevel: 1\n---\n## 规则\n- 问爱丽丝，电话 13812345678\n", encoding="utf-8")
    out = run(capsys, "--user", "alice", "publish-card", "sys-howto")
    assert "某同事" in out and "13812345678" not in out and "爱丽丝: 1" in out and "请看一遍预览" in out
    h = [x for x in out.splitlines() if x.startswith("hash: ")][0][len("hash: "):]
    dst = root / "shared" / "cards" / "sys-howto.md"
    assert not dst.exists()
    out = run(capsys, "--user", "alice", "publish-card", "sys-howto", "--yes")
    assert "--hash" in out and not dst.exists()                       # --yes 必须带 --hash
    out = run(capsys, "--user", "alice", "publish-card", "sys-howto", "--yes", "--hash", "0" * 64)
    assert "内容变了" in out and not dst.exists()
    out = run(capsys, "--user", "alice", "publish-card", "sys-howto", "--yes", "--hash", h)
    assert json.loads(out) == {"ok": True, "path": "shared/cards/sys-howto.md"} and dst.exists()
    out = run(capsys, "--user", "alice", "publish-card", "sys-howto", "--yes", "--hash", h)
    assert "--replace" in out
    out = run(capsys, "--user", "alice", "publish-card", "sys-howto", "--yes", "--replace", "--hash", h)
    assert json.loads(out)["ok"] is True
    assert "没有这个技能" in run(capsys, "--user", "alice", "publish-card", "nope")



@pytest.mark.parametrize("days", ["0", "91", "-3"])
def test_observe_days_range(root, capsys, days):
    with pytest.raises(SystemExit):
        cli.main(["--user", "alice", "observe", "--days", days])
    assert "1 到 90" in capsys.readouterr().err


@pytest.mark.parametrize("user", ["../x", "nobody"])
def test_bad_or_missing_user_friendly(root, capsys, user):
    with pytest.raises(SystemExit):
        cli.main(["--user", user, "items"])
    err = capsys.readouterr().err
    assert "Traceback" not in err and ("用户" in err)


def test_serve_binds_before_puller_starts(root, tmp_path, monkeypatch):
    from core import pipeline, web
    make_user(root, tmp_path)
    order = []

    class Srv:
        def serve_forever(self):
            order.append("serve")
    monkeypatch.setattr(web, "make_server", lambda app, *a, **k: order.append("bind") or Srv())
    monkeypatch.setattr(pipeline.Puller, "start", lambda self: order.append("puller"))
    cli.main(["--user", "alice", "serve"])
    assert order == ["bind", "puller", "serve"]


def test_serve_bind_failure_no_puller(root, tmp_path, monkeypatch):
    from core import pipeline, web
    make_user(root, tmp_path)
    started = []

    def boom(app, *a, **k):
        raise OSError("Address already in use")
    monkeypatch.setattr(web, "make_server", boom)
    monkeypatch.setattr(pipeline.Puller, "start", lambda self: started.append(1))
    with pytest.raises(OSError):
        cli.main(["--user", "alice", "serve"])
    assert started == []
