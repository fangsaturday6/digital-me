"""规则记录与分拣工具的边界，均在隔离库验证。"""
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from core import rule_records, store


def test_old_records_are_not_assigned_to_new_rules(tmp_path):
    path = tmp_path / "existing.db"
    with closing(sqlite3.connect(path)) as old:
        old.executescript("""
            create table auto_log(id integer primary key, person text, item_id text, name text,
                                  rule text, text text, status text, at int);
            insert into auto_log(rule, status, at) values('r1','sent',9);
        """)
    with closing(store.connect(path)) as con:
        assert con.execute("select rule_id from auto_log").fetchone()[0] == ""
        assert rule_records.logs(con, "") == rule_records.logs(con, "r1") == []
    store.connect(path).close()


def test_rules_merge_recent_activity_and_respect_rollback(con):
    rule_records.record(con, "r1", "ignored", "测试群", "谢谢", "", 200)
    con.rollback()
    for n in range(55):
        rule_records.record(con, "r1", "draft", "甲", f"草稿 {n}", "i", n)
    rule_records.record(con, "r2", "ignored", "乙", "无关", "", 100)
    con.execute("insert into auto_log(rule_id, name, item_id, status, text, at) values('r1','甲','i','sent','收到',60)")
    logs = rule_records.logs(con, "r1")
    assert logs[0] == {"at": 60, "name": "甲", "status": "sent", "item_id": "i", "text": "收到"}
    assert [r["at"] for r in logs] == [60, *range(54, 5, -1)]
    con.execute("update auto_log set status='undelivered'")
    assert rule_records.logs(con, "r1")[0]["status"] == "undelivered"


@pytest.mark.parametrize("tool, args, expected, item_id", [
    ("new_task", {"title": "开权限"}, "开权限", "t1"),
    ("attach", {"task": "t2", "why": "补充材料"}, "补充材料", "t2"),
    ("close_task", {"task": "t3", "why": "客户确认"}, "客户确认", "t3"),
    ("waiting", {"who": "王五", "what": "进展"}, "进展", ""),
    ("notify", {"text": "更新消息"}, "更新消息", ""),
    ("no_reply", {"why": "只是问候"}, "只是问候", ""),
])
def test_track_success_without_editing_tool_schemas(cfg, con, tool, args, expected, item_id):
    x = SimpleNamespace(title="群聊", now=20, created=["t1"])
    result = {"content": [{"text": "操作成功"}]}
    schema = {"properties": {"foo": {"type": "string"}}, "required": ["foo"]}
    tools = {k: (lambda a: result, "工具", schema) for k in (tool, "reply", "recall")}
    wrapped = rule_records.tracked(tools, x, lambda: store.connect(cfg.db_path), lambda r: "id" if r == "R1" else "", print)
    fn, desc, new_schema = wrapped[tool]
    assert desc == "工具" and new_schema["properties"]["rule"]["type"] == "string"
    assert new_schema["required"] == ["foo"] and "rule" not in schema["properties"]
    assert wrapped["reply"] is tools["reply"] and wrapped["recall"] is tools["recall"]
    assert fn(args) is fn({**args, "rule": "R2"}) is fn({**args, "rule": "R1"}) is result
    [entry] = rule_records.logs(con, "id")
    assert entry["status"] == ("ignored" if tool == "no_reply" else tool)
    assert (entry["item_id"], entry["name"], entry["at"]) == (item_id, "群聊", 20)
    assert expected in entry["text"] and "操作成功" in entry["text"]


def test_error_recording_after_success_does_not_rerun_or_hide_result():
    events, errors = [], []
    x = SimpleNamespace(title="消息", now=20)
    def db():
        raise sqlite3.OperationalError("busy")

    def fn(args):
        events.append(args)
        return {"content": [{"text": "好"}], "is_error": args["error"]}

    out = rule_records.tracked({"notify": (fn, "", {"properties": {}})}, x, db, lambda r: "id", errors.append)
    assert out["notify"][0]({"error": True, "rule": "R1"})["is_error"]
    assert not errors
    assert not out["notify"][0]({"error": False, "rule": "R1"})["is_error"]
    assert len(events) == 2 and len(errors) == 1


def test_parallel_task_uses_returned_id(cfg, con):
    x = SimpleNamespace(title="同一个群", now=30, created=["t-alpha", "t-beta"])
    result = {"content": [{"text": "建好了，编号 t-alpha，已经开办"}]}
    tools = {"new_task": (lambda _: result, "", {"properties": {}})}
    wrapped = rule_records.tracked(tools, x, lambda: store.connect(cfg.db_path), lambda _: "id", print)
    wrapped["new_task"][0]({"rule": "R", "title": "第一件事"})
    assert rule_records.logs(con, "id")[0]["item_id"] == "t-alpha"
