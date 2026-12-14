from types import SimpleNamespace

from core import notify, store


class Runner:
    def __init__(self, fail=False, rc=0):
        self.calls, self.fail, self.rc = [], fail, rc

    def __call__(self, args, **kw):
        self.calls.append(args)
        if self.fail:
            raise OSError("no osascript")
        return SimpleNamespace(returncode=self.rc)


class FakeWecom:
    def __init__(self, ok=True, boom=False):
        self.sent, self.ok, self.boom = [], ok, boom

    def notify_self(self, text):
        self.sent.append(text)
        if self.boom:
            raise RuntimeError("was down")
        return self.ok


def test_mac_notification_dedup(cfg, con):
    r = Runner()
    assert notify.send(cfg, "急事", "张三在问", key="ask:r1:1", con=con, runner=r, kind="ask") is True
    assert notify.send(cfg, "急事", "张三在问", key="ask:r1:1", con=con, runner=r, kind="ask") is False
    assert len(r.calls) == 1
    assert store.meta_get(con, "notify:ask:r1:1") is not None
    args = r.calls[0]
    assert args[:2] == ["osascript", "-e"]
    assert args[2] == 'display notification "张三在问" with title "me · 急事"'
    notify.send(cfg, "急事", "张三在问", runner=r, kind="ask")            # 没给 key 就不去重
    assert len(r.calls) == 2


def test_escape_mask_and_truncate(cfg, con):
    r = Runner()
    notify.send(cfg, 'a"b', '他说 "好\\的"，手机 13812345678' + "长" * 200, runner=r, kind="ask")
    script = r.calls[0][2]
    assert '\\"好\\\\的\\"' in script and 'title "me · a\\"b"' in script
    assert "13812345678" not in script
    assert script.count("长") < 120


def test_runner_failure_not_raised_and_not_marked(cfg, con):
    assert notify.send(cfg, "t", "b", key="k", con=con, runner=Runner(fail=True), log=lambda s: None, kind="ask") is False
    assert store.meta_get(con, "notify:k") is None


def test_wecom_off_by_default(cfg, con):
    w = FakeWecom()
    notify.send(cfg, "t", "b", runner=Runner(), conns={"wecom": w}, kind="ask")
    cfg.extra["notify"] = {"wecom": False, "wecom_to_employee_no": "E007"}
    notify.send(cfg, "t", "b", runner=Runner(), conns={"wecom": w}, kind="ask")
    cfg.extra["notify"] = {"wecom": True}                      # 开了但没配工号
    notify.send(cfg, "t", "b", runner=Runner(), conns={"wecom": w}, kind="ask")
    assert w.sent == []


def test_wecom_on(cfg, con):
    cfg.extra["notify"] = {"wecom": True, "wecom_to_employee_no": "E007"}
    w = FakeWecom()
    assert notify.send(cfg, "日报", "好了 13812345678", runner=Runner(), conns={"wecom": w}, kind="ask") is True
    assert len(w.sent) == 1 and w.sent[0].startswith("me · 日报：") and "13812345678" not in w.sent[0]
    boom = FakeWecom(boom=True)
    logs = []
    assert notify.send(cfg, "t", "b", runner=Runner(), conns={"wecom": boom}, log=logs.append, kind="ask") is True  # Mac 通知成功
    assert any("企微" in x for x in logs)


def test_nonzero_return_code_not_counted_as_sent(cfg, con):
    r = Runner(rc=1)
    assert notify.send(cfg, "t", "b", key="k2", con=con, runner=r, log=lambda s: None, kind="ask") is False
    assert store.meta_get(con, "notify:k2") is None
    assert notify.send(cfg, "t", "b", key="k2", con=con, runner=Runner(), kind="ask") is True    # 下一次还能发


def test_client_on_hands_notice_to_workbench(cfg, con):
    notify.seen(con)
    r = Runner()
    assert notify.send(cfg, "要你拍板", "张三：要不要发", key="ask:r9:1", con=con, runner=r, item="r9", kind="ask") is True
    assert r.calls == []                                           # 工作台开着就不弹 osascript
    got = notify.pending(con)
    assert [(n["title"], n["body"], n["item_id"]) for n in got] == [("要你拍板", "张三：要不要发", "r9")]
    assert notify.send(cfg, "要你拍板", "张三：要不要发", key="ask:r9:1", con=con, runner=r, item="r9", kind="ask") is False
    assert len(notify.pending(con)) == 1


def test_client_gone_falls_back_and_old_notices_dropped(cfg, con):
    import time
    now = int(time.time())
    store.meta_set(con, "client:seen", now - notify.ALIVE - 5)
    con.execute("insert into notices(title, body, item_id, at) values('旧', 'x', null, ?)", (now - notify.KEEP - 5,))
    r = Runner()
    assert notify.send(cfg, "t", "b", con=con, runner=r, kind="ask") is True
    assert len(r.calls) == 1 and notify.pending(con) == []


def test_guest_never_pops_on_host_screen(cfg, con):
    r = Runner()
    g = SimpleNamespace(**{**vars(cfg), "guest": True})
    assert notify.send(g, "要你拍板", "张三：要不要发", key="ask:g1", con=con, runner=r, item="g1", kind="ask") is True
    assert r.calls == []                                       # 不弹系统通知
    assert [n["body"] for n in notify.pending(con)] == ["张三：要不要发"]   # 等他自己开工作台看


def test_only_ask_and_error_push(cfg, con):
    """先安静：只推要本人点头的和出错了的；其余只进日报，不弹不发企微。"""
    r = Runner()
    assert notify.send(cfg, "张三的事", "他回了", key="k1", con=con, runner=r, item="i1") is True
    assert r.calls == []
    row = con.execute("select status, item_id from outbox where kind='notify'").fetchone()
    assert tuple(row) == ("quiet", "i1")
    assert notify.send(cfg, "出错了", "没发出去", key="k2", con=con, runner=r, item="i2", kind="error") is True
    assert len(r.calls) == 1
    assert con.execute("select count(*) from outbox where kind='notify' and status='sent'").fetchone()[0] == 1


def test_opened_records_once(cfg, con):
    r = Runner()
    notify.send(cfg, "等你同意", "x", con=con, runner=r, item="i1", kind="ask", now=1000)
    assert notify.opened(con, "i1", now=1300) == 1
    assert notify.opened(con, "i1", now=1400) == 0
    assert notify.stats(con, now=2000) == (1, 1, 5, 0)
