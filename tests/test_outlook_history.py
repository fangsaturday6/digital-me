"""办理工具只能看当前邮箱范围内的消息，独立的个人查询仍可查所有来源。"""
import asyncio
import time

import pytest

from core import talk, tools
from tests.test_outlook_isolation import OTHER, PERSONAL, WORK, receive
from tests.test_sort import todo


def search(cfg, item_id):
    _, handlers = tools.build(talk.Manager(cfg), 1, item_id)
    return asyncio.run(handlers[tools.name("search_history")]({"keyword": "记录", "conv": None}))


@pytest.mark.parametrize("source,conv,expected", [
    ("mail", PERSONAL + "original", {"私人记录"}),
    ("mail", OTHER + "original", {"其他记录"}),
    ("mail", WORK + "original", {"公司记录"}),
    ("wecom", "p:internal_direct:李明", {"公司记录"}),
    ("memory", "", {"公司记录"}),
    ("", "", {"公司记录", "私人记录", "其他记录"}),
])
def test_task_search_scope(cfg, con, source, conv, expected):
    todo(con, source=source, conv=conv)
    records = {PERSONAL: "私人记录", OTHER: "其他记录", WORK: "公司记录"}
    for prefix, text in records.items():
        receive(con, prefix + "incoming", key=text, at=int(time.time()))
    result = search(cfg, "t1")
    assert not result.get("is_error")
    assert {key for key in records.values() if key in result["content"][0]["text"]} == expected


def test_missing_task_cannot_become_global_search(cfg, con):
    receive(con, PERSONAL + "incoming", key="私人记录", at=int(time.time()))
    result = search(cfg, "deleted")
    assert result.get("is_error") and "私人记录" not in str(result)
