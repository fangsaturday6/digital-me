"""个人提醒保留在本机，不能经企业微信、夜间汇总或公司分拣流出。"""
import sqlite3

import pytest

from core import notify, report, store
from tests.test_notify import FakeWecom, Runner
from tests.test_outbox import at

PERSONAL = "o:abcdef0123456789:aaaa"
OTHER = "o:aaaaaaaa12345678:bbbb"
COMPANY = "m:1234"


@pytest.fixture
def wecom(cfg, con):
    cfg.extra["notify"] = {"wecom": True, "wecom_to_employee_no": "E007", "quiet": "22-8"}
    con.executemany("insert into items(id,kind,source,conv) values(?,'todo','mail',?)",
                    [("private", PERSONAL), ("company", COMPANY), ("other", OTHER)])
    con.commit()
    return FakeWecom()


@pytest.mark.parametrize("kind", ["ask", "error"])
def test_private_push_only_local(cfg, con, wecom, kind):
    now = at(10)
    notify.seen(con, now)
    assert notify.send(cfg, "个人", "私信内容", con=con, conns={"wecom": wecom}, item="private",
                       kind=kind, now=now, runner=Runner())
    assert notify.pending(con, now)[0]["body"] == "私信内容"
    assert not wecom.sent
    assert "私信内容" in notify.told_block(con, now, conv=PERSONAL)
    assert "私信内容" not in notify.told_block(con, now, conv=OTHER)
    assert "私信内容" not in notify.told_block(con, now, conv="p:direct")


def test_quiet_info_and_global_legacy(cfg, con, wecom):
    now = at(10)
    notify.send(cfg, "全局", "旧提醒", con=con, now=now)
    assert notify.send(cfg, "个人", "仅供本人", con=con, now=now, conv=PERSONAL)
    assert "仅供本人" in report.build(con, cfg, now)
    assert "仅供本人" in notify.told_block(con, now)
    assert "仅供本人" in notify.told_block(con, now, conv=PERSONAL)
    assert "旧提醒" not in notify.told_block(con, now, conv=PERSONAL)
    assert "旧提醒" in notify.told_block(con, now, n=1, conv=COMPANY)
    assert "仅供本人" not in notify.told_block(con, now, conv=COMPANY)


def test_night_separates_each_mailbox_even_if_item_removed(cfg, con, wecom):
    night, morning = at(23), at(8, 5) + 86400
    for item, body in [("private", "个人提醒"), ("company", "业务提醒"), ("other", "其他提醒")]:
        assert notify.send(cfg, "注意", body, con=con, item=item, kind="ask", now=night, runner=Runner())
    con.execute("delete from items where id='private'")
    notify.seen(con, morning)
    assert notify.flush(cfg, con, conns={"wecom": wecom}, runner=Runner(), now=morning)
    assert len(wecom.sent) == 1 and "业务提醒" in wecom.sent[0]
    assert "个人提醒" not in wecom.sent[0] and "其他提醒" not in wecom.sent[0]
    assert "个人提醒" in notify.told_block(con, morning, conv=PERSONAL)
    assert "其他提醒" not in notify.told_block(con, morning, conv=PERSONAL)
    assert "个人提醒" not in notify.told_block(con, morning, conv=COMPANY)
    assert "个人提醒" in str(notify.pending(con, morning))
    assert not notify.flush(cfg, con, conns={"wecom": wecom}, runner=Runner(), now=morning)


def test_combined_item_never_sent_to_company(cfg, con, wecom):
    con.execute("insert into item_parts(id,item_id,conv) values('part','company',?)", (PERSONAL,))
    assert notify.send(cfg, "标题", "合并内容", con=con, conns={"wecom": wecom}, item="company",
                       kind="ask", now=at(10), runner=Runner())
    assert not wecom.sent
    assert "合并内容" not in notify.told_block(con, at(10), conv=COMPANY)


def test_upgrade_existing_told_rows(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("create table told(id integer primary key, title text, body text, item_id text, at integer)")
    con.execute("insert into told values(1,'旧版','旧提醒','',1000)")
    con.commit()
    con.close()
    upgraded = store.connect(path)
    try:
        assert "旧提醒" in notify.told_block(upgraded, 1100, conv=COMPANY)
        assert "旧提醒" not in notify.told_block(upgraded, 1100, conv=PERSONAL)
    finally:
        upgraded.close()


def test_missing_item_cannot_fall_back_to_company(cfg, con, wecom):
    con.execute("delete from items where id='private'")
    assert notify.send(cfg, "标题", "原事项已被合并", con=con, conns={"wecom": wecom}, item="private",
                       kind="ask", now=at(10), runner=Runner())
    assert not wecom.sent
    assert "原事项已被合并" not in notify.told_block(con, at(10), conv=COMPANY)
