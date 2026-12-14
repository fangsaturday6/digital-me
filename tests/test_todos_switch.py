"""按账号关掉办事情（DESIGN Q62）：不列、不查、不办；已有的留着，回话照旧。"""
from core import meetings, settings, talk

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
