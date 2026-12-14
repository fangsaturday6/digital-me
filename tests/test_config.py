from core import config


def write_user(root, name="alice", body=None):
    home = root / "users" / name
    home.mkdir(parents=True)
    (home / "config.toml").write_text(body or (
        'me = "爱丽丝"\nat_me = ["@爱丽丝"]\nsources = ["wecom"]\ncreds_files = ["~/x.env"]\n'))
    return home


def test_load_defaults(tmp_path):
    home = write_user(tmp_path)
    cfg = config.load("alice", root=tmp_path)
    assert cfg.me == "爱丽丝"
    assert cfg.at_me == ("@爱丽丝",)
    assert cfg.port == 8766
    assert cfg.allow_auto is False
    assert cfg.data_dir == home / "data"
    assert cfg.db_path == home / "data" / "me.db"
    assert cfg.cards_dir == home / "cards"
    assert cfg.profile() == "姓名：爱丽丝"


def test_profile_file_used(tmp_path):
    home = write_user(tmp_path)
    (home / "profile.md").write_text("# 爱丽丝\n负责采购")
    assert config.load("alice", root=tmp_path).profile() == "# 爱丽丝\n负责采购"


def test_creds_later_file_wins(tmp_path):
    a = tmp_path / "a.env"
    a.write_text("K=1\nWAS_API_KEY='x'\n")
    b = tmp_path / "b.env"
    b.write_text('K="2"\n')
    cfg = config.Config(user="u", me="u", home=tmp_path, data_dir=tmp_path, creds_files=[str(a), str(b)])
    assert config.creds(cfg) == {"K": "2", "WAS_API_KEY": "x"}


def test_example_config_loads():
    cfg = config.load("example")
    assert cfg.me  # 真实姓名不写进测试
    assert cfg.allow_auto is False
    assert cfg.wecom["ops"]["61"] == "internal_direct"


def test_read_env_formats(tmp_path):
    f = tmp_path / "e.env"
    f.write_text("# 注释\n\nexport A=1\nB = 'two words'\n_C9=\"3\"\nD=val # 行尾注释\nE='x # y'\n1BAD=no\n", encoding="utf-8")
    assert config.read_env(f) == {"A": "1", "B": "two words", "_C9": "3", "D": "val", "E": "x # y"}


def test_load_rejects_bad_user(tmp_path):
    import pytest
    for bad in ("../x", "a/b", "", "a b"):
        with pytest.raises(ValueError):
            config.load(bad, root=tmp_path)


def test_memory_dir_default_and_override(tmp_path):
    home = write_user(tmp_path)
    assert config.load("alice", root=tmp_path).memory_dir == home / "memory"
    (home / "config.toml").write_text('me = "爱丽丝"\nmemory_dir = "~/mem-x"\n')
    from pathlib import Path
    assert config.load("alice", root=tmp_path).memory_dir == Path("~/mem-x").expanduser()
    (home / "config.toml").write_text('me = "爱丽丝"\nmemory_dir = "m2"\n')
    assert config.load("alice", root=tmp_path).memory_dir == home / "m2"


def test_extra_tables_collected(tmp_path):
    home = write_user(tmp_path)
    assert config.load("alice", root=tmp_path).extra == {}
    (home / "config.toml").write_text(
        'me = "爱丽丝"\nsources = ["wecom", "meetings"]\n'
        '[wecom]\narchive_url = "x"\n[mask]\nextra = []\n'
        '[meetings]\ndir = "/tmp/m"\nme_names = ["爱丽丝"]\n[buyer]\nurl = "http://b"\n')
    cfg = config.load("alice", root=tmp_path)
    assert cfg.extra == {"meetings": {"dir": "/tmp/m", "me_names": ["爱丽丝"]}, "buyer": {"url": "http://b"}}
    assert cfg.wecom == {"archive_url": "x"}


def test_config_default_extra_is_independent(tmp_path):
    a = config.Config(user="a", me="a", home=tmp_path, data_dir=tmp_path)
    b = config.Config(user="b", me="b", home=tmp_path, data_dir=tmp_path)
    a.extra["x"] = 1
    assert b.extra == {}
