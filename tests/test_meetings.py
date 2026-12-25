import os
from datetime import datetime

import pytest

from core import meetings, store, talk, web
from core.connectors import REGISTRY, build
from core.connectors.meetings import Meetings, parse, utterances

MID = "2026-11-20_101129"
MEETING = """---
id: 2026-11-20_101129
title: 产品组周会
started: 2026-11-20 10:11:29
ended: 2026-11-20 11:02:00
private:
---
# 会议记录

## 纪要

### 待办
- 爱丽丝：纪要里的不要

## 整理稿

[10:11:30] 说话人1：整理稿不要

## 对话

[10:11:30] 说话人1：开始吧

[10:12:00] 说话人2：爱丽丝周五前把方案给我：电话 13812345678
接着说的一行

[10:11:50] 说话人3：好

## 后台任务

[10:20:00] 说话人1：不是对话
"""
NOW = int(datetime(2026, 11, 21, 9, 0, 0).timestamp())
T = lambda h, m, s: int(datetime(2026, 11, 20, h, m, s).timestamp())  # noqa: E731


@pytest.fixture
def mdir(cfg, tmp_path):
    d = tmp_path / "meetings"
    d.mkdir()
    cfg.extra["meetings"] = {"dir": str(d), "me_names": ["小满"]}
    cfg.sources = ["meetings"]
    return d


def put(d, text=MEETING, name=MID, at=NOW - 3600):
    p = d / f"{name}.md"
    p.write_text(text, encoding="utf-8")
    os.utime(p, (at, at))
    return p


def pull(cfg, con, now=NOW):
    return Meetings(cfg).pull(con, now, lambda s: None)


def msgs(con):
    return con.execute("select * from messages order by msg_time, rowid").fetchall()


def test_reads_dialogue_only(cfg, con, mdir):
    put(mdir)
    assert pull(cfg, con) == []
    r = msgs(con)
    assert [(x["msg_time"], x["sender"], x["content"]) for x in r] == [
        (T(10, 11, 30), "说话人1", "开始吧"), (T(10, 11, 50), "说话人3", "好"),
        (T(10, 12, 0), "说话人2", "爱丽丝周五前把方案给我：电话 13812345678\n接着说的一行")]
    assert {x["conv"] for x in r} == {f"m:{MID}"} and {x["processed"] for x in r} == {0} and r[0]["inbound"] == 1


def test_private_never_kept(cfg, con, mdir):
    put(mdir)
    pull(cfg, con)
    put(mdir, MEETING.replace("private:", "private: yes"), at=NOW - 3000)
    pull(cfg, con)
    assert msgs(con) == []
    assert Meetings(cfg).label("m:x", "meeting", [])[0] == "会议：x"


def test_waits_until_settled_and_old_not_auto(cfg, con, mdir):
    put(mdir, at=NOW - 60)
    pull(cfg, con)
    assert msgs(con) == []
    pull(cfg, con, NOW + 900)
    assert len(msgs(con)) == 3
    con.execute("delete from messages")
    con.execute("delete from meta")
    pull(cfg, con, NOW + 30 * 86400)
    assert {x["processed"] for x in msgs(con)} == {1}


def test_changed_file_replaced_keeps_me(cfg, con, mdir):
    put(mdir)
    pull(cfg, con)
    assert meetings.set_me(con, cfg, MID, "说话人2")["ok"]
    con.execute("update messages set processed=1")
    put(mdir, MEETING.replace("## 纪要", "## 纪要\n新纪要"), at=NOW - 3000)   # 只补了纪要：不动
    pull(cfg, con)
    assert {x["processed"] for x in msgs(con)} == {1}
    put(mdir, MEETING.replace("开始吧", "那开始"), at=NOW - 2000)
    pull(cfg, con)
    r = msgs(con)
    assert len(r) == 3 and r[0]["content"] == "那开始" and r[2]["sender"] == "爱丽丝" and r[2]["inbound"] == 0


def test_overnight_and_formats():
    s = T(23, 50, 0)
    assert [x[0] - s for x in utterances(["[23:50:10] a：1", "[00:00:05] a：2"], s)] == [10, 605]
    assert parse("没有头") == (None, []) and parse("---\na: 1\n") == (None, [])


def test_missing_dir_explained(cfg, con, mdir, tmp_path):
    cfg.extra["meetings"]["dir"] = str(tmp_path / "none")
    assert Meetings(cfg).explain(pull(cfg, con)) == "没找到会议记录目录"


def test_registered_and_label(cfg, con, mdir):
    assert REGISTRY["meetings"] is Meetings and isinstance(build(cfg)["meetings"], Meetings)
    cfg.mask_extra = ["周会"]
    put(mdir)
    put(mdir, MEETING.replace(MID, "2026-11-20_150000").replace("title: 产品组周会", "title:"), "2026-11-20_150000")
    pull(cfg, con)
    c = Meetings(cfg)
    assert "周会" not in c.label(f"m:{MID}", "meeting", meetings.rows_of(con, MID))[0]
    assert c.label("m:2026-11-20_150000", "meeting", meetings.rows_of(con, "2026-11-20_150000")) == ("会议：11-20 15:00", "会议")
    assert "爱丽丝、小满" in c.notes


def todo(title="写方案", n=3, **kw):
    return {"title": title, "action": "周五前给", "ask": "", "card": "", "hint": "x", "link": "", "same_as": "", "msgs": [n], **kw}




def test_list_msgs_todo(cfg, con, mdir):
    put(mdir)
    pull(cfg, con)
    m = meetings.list_json(con, cfg)[0]
    assert (m["id"], m["lines"], m["finding"], m["me"], m["todos"]) == (MID, 3, True, "", 0)
    d = meetings.msgs_json(con, cfg, MID)
    assert "138****5678" in d["msgs"][2]["text"] and {s["name"] for s in d["speakers"]} == {"说话人1", "说话人2", "说话人3"}
    key = d["msgs"][1]["key"]
    assert not meetings.add_todo(con, cfg, MID, " ", [])["ok"]
    assert not meetings.add_todo(con, cfg, MID, "x", ["别处的"])["ok"]
    assert not meetings.add_todo(con, cfg, "none", "x", [])["ok"]
    r = meetings.add_todo(con, cfg, MID, "把方案发出去", [key])
    it = store.get_item(con, r["id"])
    assert it["status"] == "open" and it["action"] == "把方案发出去"
    assert meetings.msgs_json(con, cfg, MID)["msgs"][1]["hit"] and meetings.list_json(con, cfg)[0]["todos"] == 1
    assert not meetings.set_me(con, cfg, MID, "没这人")["ok"] and not meetings.find(con, cfg, "none")["ok"]


def test_find_again_really_requeues(cfg, con, mdir):
    """第一遍分拣完（事件 done）后，标说话人 / 重新找待办要真的再分拣一次，不能被事件去重吞掉。"""
    from core import sort
    from core.connectors.meetings import Meetings
    put(mdir)
    pull(cfg, con)
    conns = {"meetings": Meetings(cfg)}
    assert sort.enqueue(con, cfg, conns, NOW) > 0
    con.execute("update events set status='done'")
    assert sort.enqueue(con, cfg, conns, NOW) == 0                     # 没变就不再分拣
    assert meetings.set_me(con, cfg, MID, "说话人2")["ok"]
    assert sort.enqueue(con, cfg, conns, NOW) > 0
    assert con.execute("select count(*) from events where status='pending'").fetchone()[0] > 0


def test_talk_gets_passage_and_full_text(cfg, con, mdir, tmp_path):
    put(mdir)
    pull(cfg, con)
    r = meetings.add_todo(con, cfg, MID, "把方案发出去", [])
    work = tmp_path / "w"
    p = talk.build_prompt(con, cfg, store.get_item(con, r["id"]), work)
    assert "会议全文.txt" in p and "周五前" in p
    t = (work / "会议全文.txt").read_text()
    assert "[10:11:30] 说话人1：开始吧" in t and "13812345678" not in t
    assert talk.news(con, cfg, store.get_item(con, r["id"]), {"seen": 1}, work) == ""


def test_api(cfg, con, mdir):
    import threading

    from tests.test_web import call
    put(mdir)
    pull(cfg, con)
    app = web.App(cfg, {"meetings": Meetings(cfg)}, None)
    srv = web.make_server(app, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert call(base, "/api/meetings")[1]["meetings"][0]["id"] == MID
        assert len(call(base, f"/api/meetings/{MID}/msgs")[1]["msgs"]) == 3
        assert call(base, "/api/meetings/none/msgs")[0] == 404
        assert call(base, f"/api/meetings/{MID}/me", {"speaker": "说话人1"})[1]["ok"]
        assert call(base, f"/api/meetings/{MID}/me", {"speaker": 3})[0] == 400
        assert call(base, f"/api/meetings/{MID}/find", {})[1]["ok"]
        assert call(base, f"/api/meetings/{MID}/todo", {"text": "办", "keys": []})[1]["ok"]
        assert call(base, "/api/meetings/none/find", {})[0] == 404
        assert call(base, f"/api/meetings/{MID}/todo", {"text": "办"}, origin="http://evil.test")[0] == 403
    finally:
        srv.shutdown()


def test_polished_lines_up_with_raw(cfg, con, mdir):
    """有整理稿就一起给：对得上原话的那句，去掉了的是空串；文件变了、库还没跟上时只给原话。"""
    text = MEETING.replace("[10:11:30] 说话人1：整理稿不要", "[10:11:30] 说话人1：我们开始。\n\n[10:12:00] 说话人2：爱丽丝周五前给方案，电话 13812345678。")
    put(mdir, text)
    pull(cfg, con)
    d = meetings.msgs_json(con, cfg, MID)
    assert d["polished"] and [m["clean"] for m in d["msgs"]] == ["我们开始。", "", "爱丽丝周五前给方案，电话 138****5678。"]
    assert d["msgs"][0]["text"] == "开始吧"
    meetings.set_me(con, cfg, MID, "说话人2")                      # 标了哪个是我，照样对得上
    assert meetings.msgs_json(con, cfg, MID)["polished"]
    put(mdir, text.replace("开始吧", "那开始"))
    d = meetings.msgs_json(con, cfg, MID)
    assert not d["polished"] and "clean" not in d["msgs"][0]
    put(mdir, text.split("## 整理稿")[0] + "## 对话" + text.split("## 对话")[1])
    assert not meetings.msgs_json(con, cfg, MID)["polished"]
