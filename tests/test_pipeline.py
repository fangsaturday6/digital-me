import os

from core import pipeline, store
from tests.helpers import FakeConn, add_card, add_msg, fake_llm

REPLY = {"reply": {"needed": True, "draft": "好的", "ask": "", "card": "a", "hint": ""}, "todos": []}


class PullConn(FakeConn):
    def __init__(self, errors=(), **kw):
        super().__init__(**kw)
        self.errors = list(errors)

    def pull(self, con, now, log):
        add_msg(con, t=now)
        return self.errors

    def explain(self, errors):
        return "VPN 断了" if errors else ""


def run(cfg, conn, llm, all_cards=None):
    return pipeline.run_pull(cfg, {"wecom": conn}, all_cards or {}, llm, log=lambda *_: None, now=3000)


def events(con):
    return con.execute("select count(*) from events where part like 'new:%'").fetchone()[0]


def test_round_pulls_queues_and_records(cfg):
    llm = fake_llm(REPLY)
    out = run(cfg, PullConn(), llm)
    con = store.connect(cfg.db_path)
    assert out["failed"] == [] and events(con) == 1 and llm.calls == []   # 拉取不再调模型，判断都在分拣 run 里
    assert store.meta_get(con, "last_pull") == "3000" and store.meta_get(con, "last_error") == ""


def test_errors_shown(cfg):
    run(cfg, PullConn(errors=["#61: 404"]), fake_llm(REPLY))
    assert store.meta_get(store.connect(cfg.db_path), "last_error") == "VPN 断了"


def test_paused_skips(cfg):
    con = store.connect(cfg.db_path)
    store.meta_set(con, "paused", "1")
    con.commit()
    llm = fake_llm(REPLY)
    assert run(cfg, PullConn(), llm) is None and llm.calls == []


def test_lock_skips(cfg):
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    import fcntl
    fd = os.open(cfg.data_dir / "pull.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert run(cfg, PullConn(), fake_llm(REPLY)) is None
    finally:
        os.close(fd)
    assert run(cfg, PullConn(), fake_llm(REPLY)) is not None      # 锁放开后能跑，遗留的锁文件不挡路


def test_one_source_exception_does_not_stop_round(cfg):
    class Bad(FakeConn):
        def pull(self, con, now, log):
            raise RuntimeError("网断了")

    out = pipeline.run_pull(cfg, {"other": Bad(), "wecom": PullConn()}, {}, fake_llm(REPLY),
                            log=lambda *_: None, now=3000)
    con = store.connect(cfg.db_path)
    assert out["failed"] == [] and events(con) == 1
    assert store.meta_get(con, "last_error")


def test_auto_send_exception_does_not_stop_others(cfg):
    from core import cards
    add_card(cfg, "a", level=1)
    cfg.allow_auto = True

    class Boom(PullConn):
        def act(self, action, con, item, text):
            raise RuntimeError("发送炸了")

    run(cfg, Boom(), fake_llm(REPLY), cards.load_all(cfg.cards_dir))
    assert store.meta_get(store.connect(cfg.db_path), "last_pull") == "3000"


def test_track_next_round_returns_failed_auto_item(cfg):
    con = store.connect(cfg.db_path)
    con.execute("insert into items(id,kind,source,conv,status,auto,ext_id,send_status,sent_text,draft,updated_at)"
                " values('r1','reply','wecom','c','sent',1,'m1','queued','好的','好的',2900)")
    con.commit()

    class C(PullConn):
        def track(self, ext_id):
            return "failed"

    run(cfg, C(), fake_llm(REPLY))
    it = store.get_item(store.connect(cfg.db_path), "r1")
    assert (it["status"], it["send_status"]) == ("open", "failed")


def test_auto_send_not_tracked_by_thread(cfg, monkeypatch):
    from core import cards
    add_card(cfg, "a", level=1)
    cfg.allow_auto = True
    started = []
    monkeypatch.setattr(pipeline.actions.threading.Thread, "start", lambda self: started.append(1))
    run(cfg, PullConn(), fake_llm(REPLY), cards.load_all(cfg.cards_dir))
    assert started == []


def test_card_errors_merged_into_last_error(cfg):
    out = pipeline.run_pull(cfg, {"wecom": PullConn()}, {}, fake_llm(REPLY), log=lambda *_: None, now=3000,
                            card_errors=["技能 bad.md 写错了：缺少 name"])
    assert out is not None
    assert "技能 bad.md 写错了" in store.meta_get(store.connect(cfg.db_path), "last_error")


def test_paused_still_turns_stuck_sending_into_unknown(cfg):
    con = store.connect(cfg.db_path)
    con.execute("insert into items(id,kind,source,status,updated_at) values('r1','reply','wecom','sending',100)")
    store.meta_set(con, "paused", "1")
    con.commit()
    con.close()
    assert run(cfg, PullConn(), fake_llm(REPLY)) is None
    assert store.get_item(store.connect(cfg.db_path), "r1")["status"] == "unknown"


def test_round_runs_memory_follow_ups(cfg, monkeypatch):
    from core import memory
    seen = []
    monkeypatch.setattr(memory, "follow_ups", lambda con, cfg_, now: seen.append(now) or 0)
    run(cfg, PullConn(), fake_llm(REPLY))
    assert seen == [3000]


def test_follow_ups_error_does_not_break_round(cfg, monkeypatch):
    from core import memory

    def boom(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(memory, "follow_ups", boom)
    assert run(cfg, PullConn(), fake_llm(REPLY)) is not None
    assert store.meta_get(store.connect(cfg.db_path), "last_pull") == "3000"


def _recorder(monkeypatch, rc=None):
    """真的 notify.send（带去重），只把 osascript 换成假的。rc 是一个列表时按顺序取返回码。"""
    from types import SimpleNamespace
    from core import notify
    calls = []

    def runner(a, **kw):
        calls.append(a)
        return SimpleNamespace(returncode=rc.pop(0) if rc else 0)
    monkeypatch.setattr(pipeline, "_notify", lambda cfg_, t, b, **k: notify.send(cfg_, t, b, runner=runner, **k))
    return calls


ASK_REPLY = {"reply": {"needed": True, "draft": "好的", "ask": "涉及价格，要你拍板", "card": "", "hint": "报价"},
             "todos": []}


def test_round_reminds_new_ask_once(cfg, monkeypatch):
    calls = _recorder(monkeypatch)
    con = store.connect(cfg.db_path)
    _reply_item(con, "r-a", "涉及价格，要你拍板", "好的", 2900)
    run(cfg, PullConn(), fake_llm(ASK_REPLY))
    assert len(calls) == 1 and "涉及价格" in calls[0][2]
    rid = con.execute("select id, updated_at from items where kind='reply'").fetchone()
    assert store.meta_get(con, f"notify:ask:{rid['id']}:{rid['updated_at']}") is not None
    pipeline.run_pull(cfg, {"wecom": FakeConn()}, {}, fake_llm(ASK_REPLY), log=lambda *_: None, now=3100)
    assert len(calls) == 1      # 没有新消息，同一条不再提醒


def test_round_reminds_unknown_once(cfg, monkeypatch):
    calls = _recorder(monkeypatch)
    con = store.connect(cfg.db_path)
    con.execute("insert into items(id,kind,conv,title,status,updated_at,archived) "
                "values('r-u','reply','x','张三','unknown',10,0)")
    con.commit()
    run(cfg, PullConn(), fake_llm(REPLY))
    run(cfg, PullConn(), fake_llm(REPLY))
    assert sum("结果未确认" in c[2] for c in calls) == 1
    assert store.meta_get(con, "notify:unknown:r-u:10") is not None


def test_placeholder_ask_not_reminded(cfg, monkeypatch):
    calls = _recorder(monkeypatch)
    run(cfg, PullConn(), fake_llm(RuntimeError("挂了")))
    assert calls == []


def test_remind_error_does_not_break_round(cfg, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(pipeline, "_notify", boom)
    con = store.connect(cfg.db_path)
    _reply_item(con, "r-a", "涉及价格，要你拍板", "好的", 2900)
    assert run(cfg, PullConn(), fake_llm(ASK_REPLY)) is not None
    assert store.meta_get(con, "last_pull") == "3000" and events(con) == 1



def _reply_item(con, iid, ask, draft, updated, status="open", archived=0):
    con.execute("insert into items(id,kind,conv,title,status,ask,draft,updated_at,archived) "
                "values(?,'reply','other','张三',?,?,?,?,?)", (iid, status, ask, draft, updated, archived))
    con.commit()


def test_failed_reminder_retried_next_round(cfg, monkeypatch):
    calls = _recorder(monkeypatch, rc=[1])
    con = store.connect(cfg.db_path)
    _reply_item(con, "r-a", "要你定价格", "好的", 3000)
    run(cfg, FakeConn(), fake_llm(REPLY))
    pipeline.run_pull(cfg, {"wecom": FakeConn()}, {}, fake_llm(REPLY), log=lambda *_: None, now=3120)
    assert len(calls) == 2 and store.meta_get(con, "notify:ask:r-a:3000") is not None


def test_ask_without_draft_still_reminded(cfg, monkeypatch):
    calls = _recorder(monkeypatch)
    con = store.connect(cfg.db_path)
    _reply_item(con, "r-b", "这条碰到红线了", "", 3000)
    _reply_item(con, "r-c", pipeline.PLACEHOLDER_ASK, "", 3000)
    run(cfg, FakeConn(), fake_llm(REPLY))
    assert len(calls) == 1 and "红线" in calls[0][2]


def test_unknown_reminder_window_archived_and_key(cfg, monkeypatch):
    calls = _recorder(monkeypatch)
    con = store.connect(cfg.db_path)
    now = 200000
    _reply_item(con, "r-old", "", "", now - 86400 - 1, status="unknown")
    _reply_item(con, "r-arc", "", "", now - 10, status="unknown", archived=1)
    _reply_item(con, "r-new", "", "", now - 10, status="unknown")
    pipeline.run_pull(cfg, {"wecom": FakeConn()}, {}, fake_llm(REPLY), log=lambda *_: None, now=now)
    assert len(calls) == 1 and store.meta_get(con, f"notify:unknown:r-new:{now - 10}") is not None
    con.execute("update items set updated_at=? where id='r-new'", (now + 5,))     # 又变成未确认了：再提醒一次
    con.commit()
    pipeline.run_pull(cfg, {"wecom": FakeConn()}, {}, fake_llm(REPLY), log=lambda *_: None, now=now + 60)
    assert len(calls) == 1 and store.meta_get(con, f"notify:unknown:r-new:{now + 5}") is None   # 同一件事 1 小时只推一次
    con.execute("update told set at=at-3601")   # 过了一小时：下一轮补推
    con.commit()
    pipeline.run_pull(cfg, {"wecom": FakeConn()}, {}, fake_llm(REPLY), log=lambda *_: None, now=now + 120)
    assert len(calls) == 2


def test_old_notify_marks_cleaned(cfg):
    con = store.connect(cfg.db_path)
    now = 100 * 86400
    store.meta_set(con, "notify:ask:old:1", now - 31 * 86400)
    store.meta_set(con, "notify:ask:new:1", now - 29 * 86400)
    store.meta_set(con, "other:key", 1)
    con.commit()
    pipeline.run_pull(cfg, {"wecom": FakeConn()}, {}, fake_llm(REPLY), log=lambda *_: None, now=now)
    assert store.meta_get(con, "notify:ask:old:1") is None
    assert store.meta_get(con, "notify:ask:new:1") is not None and store.meta_get(con, "other:key") == "1"


def test_puller_steps_and_reports_once_a_day(cfg, monkeypatch):
    from core import report, settings
    import time as _t
    monkeypatch.setattr(settings, "ready", lambda c, s=None: True)
    sent, woke = [], []
    monkeypatch.setattr(report, "publish", lambda con, cfg_, now, conns=None: sent.append(now) or "日报")
    pl = pipeline.Puller(cfg, {"wecom": PullConn()}, fake_llm(REPLY), log=lambda *a: None, wake=lambda: woke.append(1))
    morning = _t.mktime(_t.strptime("2026-12-11 08:00", "%Y-%m-%d %H:%M"))
    pl.step(now=int(morning))
    con = store.connect(cfg.db_path)
    assert woke and events(con) == 1 and sent == []          # 还没到 08:30
    pl.step(now=int(morning) + 3600)
    pl.step(now=int(morning) + 3700)
    assert len(sent) == 1                                    # 一天只出一次
