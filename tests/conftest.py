import pytest

from core import config, llm, pipeline, store


@pytest.fixture
def cfg(tmp_path):
    env = tmp_path / "cred.env"
    env.write_text("BFF_KEY=bff-test\nWAS_API_KEY=was_ak_test\nWAS_BASE_URL=https://was.test\n")
    home = tmp_path / "users" / "alice"
    (home / "cards").mkdir(parents=True)
    return config.Config(
        user="alice", me="爱丽丝", home=home, data_dir=home / "data", at_me=("@爱丽丝",),
        sources=["wecom"], creds_files=[str(env)],
        wecom={"archive_url": "https://archive.test/run", "was_base_url": "https://was.default",
               "ops": {"61": "internal_direct", "59": "internal_group"}})


@pytest.fixture
def con(cfg):
    c = store.connect(cfg.db_path)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _no_ask_wait(monkeypatch):
    """要本人点的一步默认不原地等，直接延后（多数用例测的是延后、恢复那条路）；测原地等的用例自己设 ask_wait。"""
    from core import talk
    monkeypatch.setattr(talk, "ASK_WAIT", 0)


@pytest.fixture(autouse=True)
def _no_real_notify(monkeypatch):
    """测试里一律不弹真的系统通知（不执行 osascript）。要测提醒的用例自己再换成记录器。"""
    monkeypatch.setattr(pipeline, "_notify", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def _tmp_root(tmp_path, monkeypatch):
    """团队技能目录 shared/cards 一律指到临时目录，不读也不写仓库里真的 shared/。"""
    root = tmp_path / "repo"
    monkeypatch.setattr(config, "SHARED", root / "shared")
    monkeypatch.setattr(config, "KEYS", tmp_path / "keys")      # 绝不写到本机真的 ~/.config/me
    return root


@pytest.fixture(autouse=True)
def _no_real_token(tmp_path, monkeypatch):
    """不读本机真的 Claude 令牌，也不让它留在环境里影响别的用例。"""
    monkeypatch.setattr(llm, "TOKEN_FILE", tmp_path / "no-token")
    monkeypatch.delenv(llm.TOKEN_ENV, raising=False)


@pytest.fixture
def team_dir(_tmp_root):
    d = _tmp_root / "shared" / "cards"
    d.mkdir(parents=True)
    return d
