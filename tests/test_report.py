from datetime import datetime
from types import SimpleNamespace

from core import memory, proposals, report, store

NOW = int(datetime(2026, 11, 30, 8, 30).timestamp())
YDAY = int(datetime(2026, 11, 29, 15, 0).timestamp())


def item(con, iid, kind="reply", status="open", auto=0, updated=NOW, to_name="张三", sent_text="", title="t"):
    con.execute("insert into items(id,kind,source,conv,channel,title,place,to_name,draft,action,ask,status,auto,"
                "created_at,updated_at,sent_text) values(?,?,'wecom','c','internal_direct',?,'私聊',?,'','','',?,?,?,?,?)",
                (iid, kind, title, to_name, status, auto, updated, updated, sent_text))


def setup(con, cfg):
    item(con, "r1", status="sent", auto=1, updated=YDAY, to_name="张三", sent_text="好的，手机 13812345678 找我")
    item(con, "r2", status="sent", auto=1, updated=YDAY + 60, to_name="李四", sent_text="收到" + "很长" * 40)
    item(con, "r3", status="sent", auto=1, updated=YDAY - 86400)       # 前天的不算
    item(con, "r4", status="sent", auto=0, updated=YDAY)               # 本人点发送的不算
    item(con, "t1", kind="todo", title="交方案")
    item(con, "t2", kind="todo", status="done")
    proposals.add(con, "rule", "c1", "新规则", {}, "k1", NOW)
    con.commit()
    memory.add_commitment(cfg, "王五", "排期后同步", "2026-11-28", "mine", "s", "2026-11-20")
    memory.add_commitment(cfg, "赵六", "给报价", "2026-11-30", "theirs", "s", "2026-11-20")
    memory.add_commitment(cfg, "钱七", "下周再说", "2026-12-09", "mine", "s", "2026-11-20")


def test_report_sections(cfg, con):
    setup(con, cfg)
    text = report.build(con, cfg, NOW)
    lines = text.splitlines()
    assert lines[0] == "# 11-30 日报"
    assert "昨天它自己办完了 2 件" in text
    assert "回了张三：" in text and "回了李四：" in text
    assert "13812345678" not in text                     # 打码
    assert "很长" * 21 not in text                       # 发出内容截到 40 字
    assert "等你拍板 2 件" in text and "待办 1" in text and "提议 1" in text and "回复 0" in text
    assert "已过期" in text and "排期后同步" in text
    assert "今天到期" in text and "给报价" in text
    assert "下周再说" not in text
    assert "拉取：正常" in text
    assert len(lines) <= 40


def test_report_pull_error_and_empty(cfg, con):
    store.meta_set(con, "last_error", "缺少云坊 Key，手机 13900001111")
    text = report.build(con, cfg, NOW)
    assert "昨天它自己办完了 0 件" in text and "等你拍板 0 件" in text
    assert "13900001111" not in text and "缺少云坊 Key" in text


def test_report_line_cap(cfg, con):
    for i in range(30):
        memory.add_commitment(cfg, f"人{i}", f"事{i}", "2026-11-01", "mine", "s", "2026-10-20")
    assert len(report.build(con, cfg, NOW).splitlines()) <= 40


def test_save(con):
    report.save(con, "# 11-30 日报\nx", NOW)
    assert store.meta_get(con, "report:latest") == "# 11-30 日报\nx"
    assert store.meta_get(con, "report:at") == str(NOW)


def test_publish_goes_through_outbox_and_does_not_push(cfg, con):
    """日报写进发件箱（kind=digest），发件箱线程交到页面；先安静：不弹通知，只记一笔。"""
    from core import outbox
    calls = []
    runner = lambda args, **kw: calls.append(args) or SimpleNamespace(returncode=0)   # noqa: E731  假的 osascript
    text = report.publish(con, cfg, NOW, runner=runner)
    assert store.meta_get(con, "report:latest") is None   # 还没交
    row = con.execute("select * from outbox where kind='digest'").fetchone()
    assert row["status"] == "retry" and row["text"] == text
    outbox.Dispatcher(cfg, {}).tick(now=NOW)
    assert store.meta_get(con, "report:latest") == text and store.meta_get(con, "report:at") == str(NOW)
    assert con.execute("select status from outbox where id=?", (row["id"],)).fetchone()[0] == "sent"
    assert calls == []   # 不推
    assert con.execute("select count(*) from outbox where kind='notify' and status='quiet'").fetchone()[0] == 1
    assert store.meta_get(con, "notify:report:2026-11-30") is not None


def test_digest_lists_quiet_notices_and_push_stats(cfg, con):
    from core import notify
    runner = lambda args, **kw: SimpleNamespace(returncode=0)   # noqa: E731
    notify.send(cfg, "张三的事", "他说下周再说", con=con, now=NOW - 3600)
    notify.send(cfg, "等你同意", "要发给外部", con=con, item="i1", runner=runner, kind="ask", now=NOW - 5 * 86400)
    notify.send(cfg, "出错了", "没发出去", con=con, item="i2", runner=runner, kind="error", now=NOW - 2 * 86400)
    notify.opened(con, "i2", now=NOW - 2 * 86400 + 600)
    text = report.build(con, cfg, NOW)
    assert "## 没推送的提醒 1 条" in text and "他说下周再说" in text
    assert "推了 2 条，点开 1 条（一般 10 分钟后点开），1 条一天没点开" in text


def test_cli_report(cfg, monkeypatch, capsys):
    from core import __main__ as cli, config, connectors, notify
    sent = []
    monkeypatch.setattr(config, "load", lambda user: cfg)
    monkeypatch.setattr(connectors, "build", lambda c: {"wecom": object()})
    monkeypatch.setattr(notify, "send", lambda *a, **k: sent.append((a, k)) or True)
    cli.main(["--user", "alice", "report"])
    out = capsys.readouterr().out
    assert "日报" in out and sent[0][0][1] == "日报好了" and sent[0][1]["key"].startswith("report:")
    assert "wecom" in sent[0][1]["conns"] and sent[0][1]["con"] is not None


def test_report_counts_ai_work_but_not_skipped_or_manual_tasks(cfg, con):
    for name, status, ai_done in (("办理完成", "done", 1), ("无需再办", "dropped", 0), ("别人已办", "done", 0)):
        item(con, name, kind="todo", status=status, updated=YDAY, title=name)
        store.update_item(con, name, ai_done=ai_done, closed_why="确认过结果")
    con.commit()
    text = report.build(con, cfg, NOW)
    assert "昨天它自己办完了 1 件" in text and "办理完成：确认过结果" in text
    assert "无需再办" not in text and "别人已办" not in text


def test_done_yesterday_counts_auto_todo(cfg, con):
    item(con, "t9", kind="todo", status="done", auto=1, updated=YDAY, title="ONES #7 评论", sent_text="已评论\n1. 评论：...")
    item(con, "t8", kind="todo", status="done", auto=0, updated=YDAY, title="本人办的")
    con.commit()
    text = report.build(con, cfg, NOW)
    assert "昨天它自己办完了 1 件" in text and "ONES #7 评论" in text and "本人办的" not in text


def test_report_skips_disabled_sources(cfg, con):
    cfg.sources = ["wecom"]
    for i, src in (("b-ask-1", "buyer"), ("w1", "wecom")):
        con.execute("insert into items(id,kind,source,conv,title,status,created_at) values(?,?,?,?,?,?,1)",
                    (i, "todo", src, "c", "t", "open"))
    con.commit()
    assert "待办 1" in report.build(con, cfg, 2_000_000_000)
