from datetime import datetime

from core import schedules, settings, store
from tests.test_web import call, server  # noqa: F401

MON = int(datetime(2026, 12, 21, 9, 0).timestamp())      # 周一 09:00
DAY = 86400
BODY = {"title": "看日报", "what": "把昨天的日报看一遍，挑出要跟的", "days": "12345", "at": "09:00"}


def test_due_times():
    assert schedules.last_due("1", "09:00", MON) == MON and schedules.last_due("1", "09:00", MON - 1) == MON - 7 * DAY
    assert schedules.next_due("12345", "09:00", MON + 4 * DAY) == MON + 7 * DAY      # 周五办完，下次周一
    assert schedules.next_due("1", "09:00", MON - 60) == MON


def test_save_checks_fields(con):
    for bad, field in (({"title": ""}, "title"), ({"what": " "}, "what"), ({"days": ""}, "days"), ({"days": "18"}, "days"), ({"at": "9:00"}, "at"), ({"at": "25:00"}, "at")):
        assert schedules.save(con, {**BODY, **bad})["field"] == field
    assert schedules.save(con, {**BODY, "days": [5, 1, 1]})["ok"]
    assert con.execute("select days from schedules").fetchone()[0] == "15"
    assert not schedules.save(con, BODY, sid=99)["ok"]


def _go(con):
    said = []

    def start(iid, text):
        said.append((iid, text))
        return {"ok": True}
    return said, start


def test_fire_once_and_catch_up(cfg, con):
    said, start = _go(con)
    schedules.save(con, BODY, now=MON - 60)
    assert schedules.fire(con, cfg, start, MON - 1) == []                 # 没到点
    ids = schedules.fire(con, cfg, start, MON + 1)
    assert len(ids) == 1 and schedules.fire(con, cfg, start, MON + 30) == []      # 同一个点只办一次
    it = store.get_item(con, ids[0])
    assert (it["kind"], it["source"], it["title"], it["action"], it["status"]) == ("todo", "schedule", "看日报", BODY["what"], "open")
    con.execute("update items set status='done' where id=?", (ids[0],))
    late = schedules.fire(con, cfg, start, MON + 3 * DAY + 7200)          # 关机三天：只补最近一次
    assert len(late) == 1 and late != ids and "补办" in said[-1][1] and len(said) == 2


def test_open_item_is_reused_and_running_is_skipped(cfg, con):
    said, start = _go(con)
    sid = schedules.save(con, BODY, now=MON - 60)["id"]
    first = schedules.fire(con, cfg, start, MON)[0]
    assert schedules.fire(con, cfg, start, MON + DAY) == [first] and "上次还没办完" in said[-1][1]
    con.execute("insert into talks(item_id,status) values(?,'running')", (first,))
    schedules.fire(con, cfg, start, MON + 2 * DAY)
    assert len(said) == 2 and "跳过" in schedules.to_json(con, cfg)["list"][0]["note"]
    assert not schedules.run_now(con, sid, start)["ok"]


def test_off_blocked_and_time_change_never_back_run(cfg, con):
    said, start = _go(con)
    sid = schedules.save(con, BODY, now=MON - 60)["id"]
    schedules.switch(con, sid, False, now=MON - 30)
    assert schedules.fire(con, cfg, start, MON + 5) == []
    schedules.switch(con, sid, True, now=MON + 60)                        # 过了点才打开：不补
    assert schedules.fire(con, cfg, start, MON + 90) == []
    schedules.save(con, {**BODY, "at": "08:00"}, sid, now=MON + 100)      # 改成更早的点：也不补
    assert schedules.fire(con, cfg, start, MON + 120) == []
    settings.update(cfg, go=False)
    assert schedules.fire(con, cfg, start, MON + DAY) == [] and schedules.to_json(con, cfg)["blocked"]
    settings.update(cfg, go=True)
    assert len(schedules.fire(con, cfg, start, MON + DAY + 60)) == 1      # 去办重新打开：补最近一次
    assert schedules.delete(con, sid)["ok"] and not schedules.delete(con, sid)["ok"] and len(said) == 1


def test_manager_tick_fires(cfg, con, monkeypatch):
    from core import talk
    schedules.save(con, BODY, now=MON - 60)
    con.execute("update schedules set last_due=0")
    con.commit()
    got = []
    monkeypatch.setattr(talk.Manager, "start", lambda self, iid, text="", **k: got.append(iid) or {"ok": True})
    talk.Manager(cfg, {}).tick(spawn=False)
    talk.Manager(cfg, {}).tick(spawn=False)
    assert len(got) == 1 and got[0].startswith("t-s")


def test_api(server):  # noqa: F811
    base, _ = server
    sid = call(base, "/api/schedules", BODY)[1]["id"]
    assert call(base, f"/api/schedules/{sid}/off", {})[1]["ok"] and not call(base, "/api/schedules")[1]["list"][0]["enabled"]
    assert call(base, f"/api/schedules/{sid}", {**BODY, "at": "10:30"})[1]["ok"] and call(base, "/api/schedules")[1]["list"][0]["at"] == "10:30"
    assert call(base, f"/api/schedules/{sid}/delete", {})[1]["ok"] and call(base, "/api/schedules")[1]["list"] == []
    s = call(base, "/api/sites", {"name": "站", "url": "a.test/login", "username": "u", "password": "p-secret"})[1]["id"]
    assert "p-secret" not in str(call(base, "/api/sites")[1]) and call(base, f"/api/sites/{s}/delete", {})[1]["ok"]
    assert call(base, "/api/engine", {"engine": "codex"})[1]["ok"] and call(base, "/api/state")[1]["settings"]["engine"] == "codex"
