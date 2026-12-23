"""按账号关掉办事情（DESIGN Q62）：不列、不查、不办；已有的留着，回话照旧。"""
import json

from core import meetings, settings, talk


def test_legacy_only_does_not_lock_todos(cfg, con):
    settings.path(cfg).write_text('{"only":true,"auto":"on","browser":false}')
    caps = settings.to_json(cfg)["caps"]
    assert caps["todos"] == {"on": True, "locked": False, "why": ""}
    assert "only" not in caps and "only" not in settings.load(cfg)
    assert not settings.set_cap(cfg, "only", True)["ok"]
    assert settings.set_cap(cfg, "todos", False)["ok"]
    assert json.loads(settings.path(cfg).read_text()) == {"auto": "on", "browser": False, "todos": False}


def test_legacy_explicit_todos_off_can_be_enabled(cfg, con):
    settings.path(cfg).write_text('{"only":true,"todos":false}')
    assert not settings.load(cfg)["todos"]
    assert settings.set_cap(cfg, "todos", True)["ok"]
    assert settings.load(cfg)["todos"]


def test_default_on_even_for_guest(cfg, con):
    cfg.guest = True
    assert settings.load(cfg)["todos"] and settings.to_json(cfg)["caps"]["todos"] == {"on": True, "locked": False, "why": ""}
    assert settings.set_cap(cfg, "todos", False)["ok"] and not settings.load(cfg)["todos"]
    assert settings.set_cap(cfg, "todos", True)["ok"] and settings.load(cfg)["todos"]




def test_off_blocks_doing(cfg, con):
    con.execute("insert into items(id,kind,source,conv,channel,title,place,action,status,created_at,updated_at,last_msg_time) "
                "values('t-1','todo','wecom','p:internal_direct:张三','internal_direct','旧事','来自 张三 · 私聊','去办','open',1,1,1)")
    con.commit()
    settings.set_cap(cfg, "todos", False)
    assert "办事情" in talk.Manager(cfg, {}).start("t-1")["error"]
    assert "办事情" in meetings.add_todo(con, cfg, "x", "做", [])["error"] and "办事情" in meetings.find(con, cfg, "x")["error"]
