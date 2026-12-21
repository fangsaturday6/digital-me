"""发件箱：send 没发出去的按 1/5/30 分钟重发、结果交回那件事；给本人的提醒按节奏推（docs/ALWAYS-ON.md 第 8 节）。"""
import asyncio
import json
import socket
import time
import urllib.error

import pytest

from core import inbox, notify, outbox, store, talk
from tests.test_talk_run import Script, drive, item, mgr, progress, wecom

SEND = "mcp__me__send"


def flaky(*results):
    """按顺序返回结果的企微：'ok' 发成，'retry' 临时没发出去，'bad' 彻底发不了，'unknown' 结果不明。"""
    c = wecom()
    seq = list(results)

    def send_to(con, it, name, text):
        c.sent.append((name, text))
        r = seq.pop(0) if seq else "ok"
        return {"ok": {"ok": True, "ext_id": "9", "status": "sent"},
                "retry": {"ok": False, "retry": True, "error": "通讯录查不了，没发出去，稍后再试"},
                "bad": {"ok": False, "error": "通讯录里没有唯一的「张三」，没发出去"},
                "unknown": {"ok": False, "unknown": True, "error": "发送结果没确认，先别重发"}}[r]
    c.send_to = send_to
    return c


def send(m, args):
    _, h = talk.tools.build(m, 1, "t1")
    return asyncio.run(h[SEND](args))


def disp(cfg, conns, told=None):
    told = [] if told is None else told
    return outbox.Dispatcher(cfg, conns, log=lambda *a: None,
                             notify_fn=lambda cfg, t, b, **k: told.append((t, b, k)) or True), told


def row(con):
    return con.execute("select * from outbox order by id desc").fetchone()


def events(con):
    return [json.loads(r["body"]) | {"kind": r["kind"]} for r in con.execute("select * from events where kind='outbox'")]


# ---------- send 工具 ----------
def test_temporary_failure_queued_for_retry(cfg, con):
    item(con)
    w = flaky("retry")
    m = mgr(cfg, {"wecom": w})
    out = send(m, {"text": "报价发您", "to": "张三", "await_reply": True, "follow_up_hours": 2})
    text = out["content"][0]["text"]
    assert not out.get("is_error") and "自动重发" in text and "不要自己再发" in text
    r = row(con)
    assert r["status"] == "retry" and r["tries"] == 0 and r["to_name"] == "张三"
    assert 50 <= r["next_at"] - time.time() <= 70
    assert json.loads(r["args"])["await_reply"] is True
    assert not con.execute("select 1 from awaits").fetchone()   # 还没发出去，不登记在等


def test_permanent_failure_not_retried(cfg, con):
    item(con)
    out = send(mgr(cfg, {"wecom": flaky("bad")}), {"text": "x", "to": "张三"})
    assert out["is_error"] and row(con)["status"] == "failed"


def test_unknown_result_not_retried(cfg, con):
    item(con)
    out = send(mgr(cfg, {"wecom": flaky("unknown")}), {"text": "x", "to": "张三"})
    assert out["is_error"] and "先别重发" in out["content"][0]["text"] and row(con)["status"] == "unknown"


# ---------- 重发 ----------
def test_retry_succeeds_and_tells_task(cfg, con):
    item(con)
    w = flaky("retry", "ok")
    send(mgr(cfg, {"wecom": w}), {"text": "报价发您", "to": "张三", "await_reply": True, "follow_up_hours": 2})
    d, told = disp(cfg, {"wecom": w})
    now = time.time()
    assert d.tick(now) == 0 and len(w.sent) == 1          # 还没到点
    assert d.tick(now + 61) == 1
    r = row(con)
    assert r["status"] == "sent" and r["tries"] == 1 and len(w.sent) == 2
    assert con.execute("select person from awaits").fetchone()[0] == "张三"   # 发出去了才登记在等
    ev = events(con)
    assert len(ev) == 1 and "重发成功" in ev[0]["text"] and "报价发您" in ev[0]["text"]
    assert inbox.has_pending(con, inbox.part_of("t1")) and told == []


def test_retry_gaps_then_give_up(cfg, con):
    item(con)
    w = flaky("retry", "retry", "retry", "retry")
    send(mgr(cfg, {"wecom": w}), {"text": "x", "to": "张三"})
    d, told = disp(cfg, {"wecom": w})
    t = time.time()
    for gap in outbox.GAPS:
        t += gap + 1
        assert d.tick(t) == 1
    assert len(w.sent) == 4 and row(con)["status"] == "failed" and row(con)["tries"] == 3
    assert d.tick(t + 9999) == 0
    ev = events(con)
    assert len(ev) == 1 and "没发出去" in ev[0]["text"]
    assert told and told[0][0] == "出错了" and told[0][2].get("item") == "t1"


def test_retry_hits_unknown_stops(cfg, con):
    item(con)
    w = flaky("retry", "unknown")
    send(mgr(cfg, {"wecom": w}), {"text": "x", "to": "张三"})
    d, told = disp(cfg, {"wecom": w})
    d.tick(time.time() + 61)
    assert row(con)["status"] == "unknown" and d.tick(time.time() + 9999) == 0
    assert "先别重发" in events(con)[0]["text"] and told[0][0] == "出错了"


@pytest.mark.parametrize("how", ["closed", "stopped"])
def test_no_retry_after_task_closed_or_stopped(cfg, con, how):
    item(con)
    w = flaky("retry")
    m = mgr(cfg, {"wecom": w})
    Script(m, ["S", ("end",)])
    tid = m.start("t1")["talk_id"]
    drive(m, con)
    send(m, {"text": "x", "to": "张三"})
    if how == "closed":
        con.execute("update items set status='done' where id='t1'")
    else:
        con.execute("update talks set status='stopped' where id=?", (tid,))
    con.commit()
    d, _ = disp(cfg, {"wecom": w})
    d.tick(time.time() + 61)
    assert row(con)["status"] == "dropped" and len(w.sent) == 1 and not events(con)


def test_restart_mid_send_marks_unknown(cfg, con):
    item(con)
    send(mgr(cfg, {"wecom": flaky("retry")}), {"text": "x", "to": "张三"})
    con.execute("update outbox set status='sending'")
    con.commit()
    d, told = disp(cfg, {})
    assert d.recover() == 1
    assert row(con)["status"] == "unknown" and "先别重发" in events(con)[0]["text"]


def test_task_sees_outbox_event(cfg, con):
    item(con)
    w = flaky("retry", "ok")
    m = mgr(cfg, {"wecom": w})
    sc = Script(m, ["S", ("tool", SEND, {"text": "报价发您", "to": "张三"}, "u1"), progress("doing", "等发出去"), ("end",)],
                ["S", progress("done", "发了"), ("end",)])
    m.start("t1")
    drive(m, con)
    d, _ = disp(cfg, {"wecom": w})
    d.tick(time.time() + 61)
    drive(m, con)
    assert "重发成功" in sc.prompts[-1] and store.get_item(con, "t1")["status"] == "done"


# ---------- 连接器标出「确定没发出去、可以重发」 ----------
def _wecom_conn(cfg, boom):
    from core.connectors.wecom import Wecom

    def http(*a, **k):
        raise boom
    return Wecom(cfg, http=http)


@pytest.mark.parametrize("boom,retry", [
    (urllib.error.URLError(ConnectionRefusedError(61, "refused")), True),
    (urllib.error.URLError(socket.gaierror(8, "nodename")), True),
    (urllib.error.HTTPError("u", 502, "bad gateway", {}, None), True),
    (urllib.error.URLError(socket.timeout("timed out")), False),
    (TimeoutError("timed out"), False),
    (urllib.error.HTTPError("u", 500, "err", {}, None), False),
])
def test_wecom_connect_failure_is_retryable(cfg, boom, retry):
    r = _wecom_conn(cfg, boom)._send({"WAS_API_KEY": "k"}, {"recipient_employee_no": "1"}, "张三", "x")
    assert not r["ok"] and bool(r.get("retry")) is retry and bool(r.get("unknown")) is not retry


def test_tracked_failed_is_retryable(cfg, con):
    item(con)
    w = wecom()
    w.send_to = lambda con, it, name, text: {"ok": True, "ext_id": "9", "status": "failed"}
    r = talk.say(con, cfg, {"wecom": w}, "t1", "x", "张三", sleep=lambda s: None)
    assert not r["ok"] and r.get("retry")


# ---------- 给本人的提醒：节奏 ----------
class Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, args, **kw):
        self.calls.append(args)
        return type("R", (), {"returncode": 0})()


def at(h, m=0):
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1))


def test_same_item_once_an_hour(cfg, con):
    r = Runner()
    t = at(10)
    assert notify.send(cfg, "等你同意", "a", con=con, runner=r, item="t1", now=t, kind="ask")
    assert not notify.send(cfg, "等你同意", "b", con=con, runner=r, item="t1", now=t + 600, kind="ask")
    assert notify.send(cfg, "等你同意", "c", con=con, runner=r, item="t2", now=t + 600, kind="ask")   # 别的事不受影响
    assert notify.send(cfg, "急事", "d", con=con, runner=r, item="t1", now=t + 700, urgent=True, kind="ask")
    assert notify.send(cfg, "等你同意", "e", con=con, runner=r, item="t1", now=t + 4400, kind="ask")
    assert len(r.calls) == 4


def test_quiet_hours_hold_then_flush(cfg, con):
    cfg.extra["notify"] = {"quiet": "22-8"}
    r = Runner()
    night = at(23)
    assert notify.send(cfg, "等你同意", "改报价", key="k1", con=con, runner=r, item="t1", now=night, kind="ask")
    assert notify.send(cfg, "等你同意", "改报价", key="k1", con=con, runner=r, item="t1", now=night + 60, kind="ask") is False  # 同一个 key 不再攒
    assert notify.send(cfg, "急事", "服务器挂了", con=con, runner=r, now=night + 120, urgent=True, kind="ask")
    assert len(r.calls) == 1 and "服务器挂了" in r.calls[0][2]
    assert notify.flush(cfg, con, runner=r, now=night + 300) == 0          # 还在夜里
    assert notify.flush(cfg, con, runner=r, now=at(8, 5) + 86400) == 1
    assert len(r.calls) == 2 and "夜里" in r.calls[1][2] and "改报价" in r.calls[1][2]
    assert notify.flush(cfg, con, runner=r, now=at(8, 10) + 86400) == 0


@pytest.mark.parametrize("spec,h,quiet", [("22-8", 23, True), ("22-8", 7, True), ("22-8", 8, False),
                                          ("22-8", 12, False), ("1-5", 3, True), ("1-5", 23, False), ("", 3, False)])
def test_quiet_window(cfg, spec, h, quiet):
    cfg.extra["notify"] = {"quiet": spec}
    assert notify.quiet(cfg, at(h)) is quiet


# ---------- 附件 ----------
def test_send_with_files_checks_folder(cfg, con):
    item(con)
    w = wecom()
    got = []
    w.send_to = lambda con, it, name, text, **kw: got.append(kw.get("files")) or {"ok": True, "ext_id": "9", "status": "sent"}
    m = mgr(cfg, {"wecom": w})
    work = talk.talk_dir(cfg, 1) / "work"
    (work / "发张三").mkdir(parents=True)
    (work / "发张三" / "图.png").write_bytes(b"x")
    (work / "空.txt").write_bytes(b"")
    out = send(m, {"text": "图发你", "to": "张三", "files": ["发张三/图.png"]})
    assert not out.get("is_error") and got == [[(work / "发张三" / "图.png").resolve()]]
    assert "[附件：图.png]" in con.execute("select text from outbox order by id desc").fetchone()[0]
    for bad, why in ((["../../x"], "不在这件事的文件夹里"), (["空.txt"], "是空的"), (["a"] * 10, "最多发 9 个")):
        out = send(m, {"to": "张三", "files": bad})
        assert out.get("is_error") and why in out["content"][0]["text"]
    out = send(m, {"to": "张三"})
    assert out.get("is_error") and "附件" in out["content"][0]["text"]


def test_only_file_to_default_conv_needs_wecom(cfg, con):
    item(con, source="meetings")
    (talk.talk_dir(cfg, 1) / "work").mkdir(parents=True)
    (talk.talk_dir(cfg, 1) / "work" / "a.png").write_bytes(b"x")
    r = talk.say(con, cfg, {"meetings": wecom()}, "t1", "", files=[talk.talk_dir(cfg, 1) / "work" / "a.png"])
    assert not r["ok"] and "附件" in r["error"]
