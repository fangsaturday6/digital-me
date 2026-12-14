import pytest

from core import actions, cards, perms, store
from tests.helpers import FakeConn, add_card


def put_reply(con, id_="r1", card="a", draft="草稿", to_name="张三", status="open", auto=0):
    con.execute("insert into items(id,kind,source,conv,card,draft,to_name,status,auto) values(?,?,?,?,?,?,?,?,?)",
                (id_, "reply", "wecom", "p:internal_direct:张三", card, draft, to_name, status, auto))
    con.commit()


def auto_ready(cfg, level=1):
    add_card(cfg, "a", level=level)
    return cards.load_all(cfg.cards_dir)


OK = lambda: ""  # noqa: E731  自动回复的保险都过了


def outcomes(con):
    return [r["outcome"] for r in con.execute("select outcome from feedback order by id")]


def test_send_as_is_is_adopted(cfg, con):
    put_reply(con)
    conn = FakeConn()
    r = actions.send(con, cfg, {"wecom": conn}, {}, "r1", "草稿", track=False)
    assert r == {"ok": True, "message_id": "m1"}
    assert conn.sent == ["草稿"]
    assert store.get_item(con, "r1")["status"] == "sent"
    assert outcomes(con) == ["adopted"]


def test_send_edited_records_but_keeps_level(cfg, con):
    add_card(cfg, "a", level=1)
    put_reply(con)
    actions.send(con, cfg, {"wecom": FakeConn()}, cards.load_all(cfg.cards_dir), "r1", "改过的", track=False)
    assert outcomes(con) == ["edited"]
    assert perms.started(cfg, "a")     # 第 3 阶段起不再被程序收权，只记账


def test_auto_send_uses_draft_and_no_feedback(cfg, con):
    put_reply(con)
    conn = FakeConn()
    actions.send(con, cfg, {"wecom": conn}, auto_ready(cfg), "r1", None, auto=True, track=False, recheck=OK)
    assert conn.sent == ["草稿"] and store.get_item(con, "r1")["auto"] == 1
    assert outcomes(con) == []


def test_send_guards(cfg, con):
    put_reply(con, id_="g", to_name="")
    put_reply(con, id_="s", status="sent")
    conns = {"wecom": FakeConn()}
    assert "企微里回" in actions.send(con, cfg, conns, {}, "g", "x", track=False)["error"]
    assert actions.send(con, cfg, conns, {}, "s", "x", track=False)["error"] == "这条已经处理过了"
    assert actions.send(con, cfg, conns, {}, "nope", "x", track=False)["error"] == "找不到这条"
    put_reply(con, id_="e")
    assert actions.send(con, cfg, conns, {}, "e", "  ", track=False)["error"] == "回复是空的"


def test_send_failure_keeps_open(cfg, con):
    put_reply(con)
    r = actions.send(con, cfg, {"wecom": FakeConn(ok=False)}, {}, "r1", "草稿", track=False)
    assert r["ok"] is False and store.get_item(con, "r1")["status"] == "open"


def test_finish_done_drop_wrong(cfg, con):
    add_card(cfg, "a", level=1)
    all_ = cards.load_all(cfg.cards_dir)
    con.execute("insert into items(id,kind,card,status) values('t1','todo','a','open'), ('t2','todo','a','open')")
    put_reply(con, id_="r9", status="sent", auto=1)
    assert actions.finish(con, all_, "t1", "done") == {"ok": True}
    assert actions.finish(con, all_, "r9", "wrong", reason="理解错了") == {"ok": True, "demoted": False}
    assert actions.finish(con, all_, "t2", "drop", reason="不是我的事") == {"ok": True}
    assert outcomes(con) == ["adopted", "corrected", "rejected"]
    assert store.get_item(con, "t2")["status"] == "dropped"
    assert actions.finish(con, all_, "t1", "wrong")["ok"] is False      # 不是自动做的，不能纠正


def test_reply_done_is_bypassed(cfg, con):
    put_reply(con)
    actions.finish(con, {}, "r1", "done")
    assert outcomes(con) == ["bypassed"]


def test_set_card_auto(cfg, con):
    """放权是权限规则 Start(技能)，不写进技能文件。"""
    add_card(cfg, "a")
    all_ = cards.load_all(cfg.cards_dir)
    assert actions.set_card_auto(con, cfg, all_, "a", True) == {"ok": True, "auto": True}
    assert perms.started(cfg, "a") and "level" not in all_["a"].path.read_text(encoding="utf-8")
    assert actions.set_card_auto(con, cfg, all_, "a", 1)["ok"] is False
    assert actions.set_card_auto(con, cfg, all_, "nope", True)["ok"] is False
    assert actions.set_card_auto(con, cfg, all_, "a", False)["ok"] and not perms.started(cfg, "a")


def test_track_send_marks_failed_back_open(cfg, con):
    put_reply(con, status="sent")
    con.execute("update items set ext_id='m1' where id='r1'")
    con.commit()

    class C(FakeConn):
        def track(self, ext_id):
            return "failed"

    actions.track_send(cfg, C(), "r1", "m1", sleep=lambda s: None)
    it = store.get_item(con, "r1")
    assert (it["status"], it["send_status"]) == ("open", "failed")


def test_send_claims_atomically(cfg, con):
    put_reply(con)
    inner = []

    class Reenter(FakeConn):
        def act(self, action, con_, item, text):
            inner.append(actions.send(con, cfg, {"wecom": self}, {}, "r1", "草稿", track=False))
            return super().act(action, con_, item, text)

    conn = Reenter()
    r = actions.send(con, cfg, {"wecom": conn}, {}, "r1", "草稿", track=False)
    assert r["ok"] is True
    assert inner == [{"ok": False, "error": "这条已经处理过了"}]
    assert conn.sent == ["草稿"]


def test_send_failure_and_unknown_release_claim(cfg, con):
    put_reply(con, id_="u")

    class U(FakeConn):
        def act(self, action, con_, item, text):
            return {"ok": False, "unknown": True, "error": "不确定"}

    assert actions.send(con, cfg, {"wecom": U()}, {}, "u", "x", track=False)["ok"] is False
    assert store.get_item(con, "u")["status"] == "unknown"


def test_apply_track_ignores_stale_ext_id(cfg, con):
    put_reply(con, status="sent")
    con.execute("update items set ext_id='new' where id='r1'")
    con.commit()
    actions.apply_track(con, "r1", "old", "failed")
    it = store.get_item(con, "r1")
    assert it["status"] == "sent" and it["send_status"] != "failed"


def test_resend_after_failed_records_no_feedback(cfg, con):
    put_reply(con, status="sent")
    con.execute("update items set status='open', send_status='failed', ext_id='m0' where id='r1'")
    con.commit()
    actions.send(con, cfg, {"wecom": FakeConn()}, {}, "r1", "草稿", track=False)
    assert outcomes(con) == []
    assert store.get_item(con, "r1")["status"] == "sent"


def test_track_pending_checks_only_recent_unfinished(cfg, con):
    seen = []

    class C(FakeConn):
        def track(self, ext_id):
            seen.append(ext_id)
            return "failed"

    for i, (st, ts) in enumerate([("queued", 9000), ("success", 9000), ("queued", 1000), (None, 9000)]):
        con.execute("insert into items(id,kind,source,status,ext_id,send_status,updated_at) values(?,?,?,?,?,?,?)",
                    (f"x{i}", "reply", "wecom", "sent", f"e{i}", st, ts))
    con.commit()
    actions.track_pending(con, {"wecom": C()}, 10000)
    assert sorted(seen) == ["e0", "e3"]
    assert store.get_item(con, "x0")["status"] == "open" and store.get_item(con, "x1")["status"] == "sent"


def test_track_pending_turns_stuck_sending_into_unknown(cfg, con):
    put_reply(con, id_="a", status="sending")
    put_reply(con, id_="b", status="sending")
    con.execute("update items set updated_at=9000 where id='a'")
    con.execute("update items set updated_at=9900 where id='b'")
    con.commit()
    actions.track_pending(con, {"wecom": FakeConn()}, 10000)
    assert store.get_item(con, "a")["status"] == "unknown" and "发送中断" in store.get_item(con, "a")["ask"]
    assert store.get_item(con, "b")["status"] == "sending"


def test_finish_allows_unknown_done_and_drop(cfg, con):
    put_reply(con, id_="u1", status="unknown")
    put_reply(con, id_="u2", status="unknown")
    assert actions.finish(con, {}, "u1", "done") == {"ok": True}
    assert actions.finish(con, {}, "u2", "drop") == {"ok": True}
    assert outcomes(con) == ["bypassed", "rejected"]
    assert store.get_item(con, "u1")["status"] == "done"


def test_apply_track_failed_on_archived_only_sets_send_status(cfg, con):
    put_reply(con, status="sent")
    con.execute("update items set ext_id='m1', archived=1 where id='r1'")
    con.commit()
    actions.apply_track(con, "r1", "m1", "failed")
    it = store.get_item(con, "r1")
    assert (it["status"], it["send_status"], it["draft"]) == ("sent", "failed", "草稿")


def test_send_uses_reread_item_after_claim(cfg, con, monkeypatch):
    put_reply(con)
    con.execute("update items set send_status='failed' where id='r1'")
    con.commit()
    real = store.get_item
    calls = []

    def fake(c, i):
        calls.append(1)
        r = real(c, i)
        if len(calls) == 1:
            d = dict(r)
            d["send_status"] = None
            return d
        return r

    monkeypatch.setattr(actions.store, "get_item", fake)
    actions.send(con, cfg, {"wecom": FakeConn()}, {}, "r1", "草稿", track=False)
    assert outcomes(con) == []


def _stale_first(monkeypatch, stale_draft):
    real = store.get_item
    calls = []

    def fake(c, i):
        calls.append(1)
        r = real(c, i)
        if len(calls) == 1:
            d = dict(r)
            d["draft"] = stale_draft
            return d
        return r

    monkeypatch.setattr(actions.store, "get_item", fake)


def test_auto_send_uses_draft_after_claim(cfg, con, monkeypatch):
    put_reply(con, draft="新草稿")
    _stale_first(monkeypatch, "旧草稿")
    conn = FakeConn()
    actions.send(con, cfg, {"wecom": conn}, auto_ready(cfg), "r1", None, auto=True, track=False, recheck=OK)
    assert conn.sent == ["新草稿"] and store.get_item(con, "r1")["sent_text"] == "新草稿"


def test_auto_send_empty_draft_after_claim_releases(cfg, con, monkeypatch):
    put_reply(con, draft="")
    _stale_first(monkeypatch, "旧草稿")
    conn = FakeConn()
    r = actions.send(con, cfg, {"wecom": conn}, auto_ready(cfg), "r1", None, auto=True, track=False, recheck=OK)
    assert r == {"ok": False, "error": "回复是空的"} and conn.sent == []
    assert store.get_item(con, "r1")["status"] == "open"


def test_result_writeback_respects_claim(cfg, con):
    put_reply(con)

    class Racy(FakeConn):
        def act(self, action, con_, item, text):
            con_.execute("update items set status='open' where id='r1'")
            con_.commit()
            return super().act(action, con_, item, text)

    r = actions.send(con, cfg, {"wecom": Racy()}, {}, "r1", "草稿", track=False)
    it = store.get_item(con, "r1")
    assert r["ok"] is True and it["status"] == "open"
    assert it["ext_id"] == "m1" and it["sent_text"] == "草稿"
    assert outcomes(con) == []


def test_auto_send_with_ask_goes_back_to_open(cfg, con, monkeypatch):
    put_reply(con)
    real = store.get_item
    calls = []

    def fake(c, i):
        calls.append(1)
        r = real(c, i)
        if len(calls) == 1:
            return r
        con.execute("update items set ask='碰红线了' where id=?", (i,))
        con.commit()
        return real(c, i)

    monkeypatch.setattr(actions.store, "get_item", fake)
    conn = FakeConn()
    r = actions.send(con, cfg, {"wecom": conn}, auto_ready(cfg), "r1", None, auto=True, track=False, recheck=OK)
    assert r == {"ok": False, "error": "需要本人拍板，没有自动发"} and conn.sent == []
    assert real(con, "r1")["status"] == "open"


def test_settle_failure_after_send_reports_sent(cfg, con, monkeypatch):
    put_reply(con)
    conn = FakeConn()
    monkeypatch.setattr(actions, "_settle", lambda *a, **k: 1 / 0)
    r = actions.send(con, cfg, {"wecom": conn}, {}, "r1", "草稿", track=False)
    assert r == {"ok": False, "sent": True, "message_id": "m1", "error": "已经发出去了，但没记上，别重发"}
    assert conn.sent == ["草稿"]


def test_settle_rowcount_zero_on_unknown_becomes_sent(cfg, con):
    put_reply(con)

    class Racy(FakeConn):
        def act(self, action, con_, item, text):
            con_.execute("update items set status='unknown', ask='发送中断' where id='r1'")
            con_.commit()
            return super().act(action, con_, item, text)

    r = actions.send(con, cfg, {"wecom": Racy()}, {}, "r1", "草稿", track=False)
    it = store.get_item(con, "r1")
    assert r["ok"] is True
    assert (it["status"], it["ask"], it["ext_id"], it["sent_text"], it["send_status"]) == \
        ("sent", "", "m1", "草稿", "queued")


def test_reopen_unknown_item(cfg, con):
    put_reply(con, status="unknown")
    con.execute("update items set sent_text='发出的话', ask='发送中断', send_status='queued' where id='r1'")
    con.commit()
    assert actions.reopen(con, "r1") == {"ok": True}
    it = store.get_item(con, "r1")
    assert (it["status"], it["draft"], it["ask"], it["send_status"]) == \
        ("open", "发出的话", "上次结果没确认，确认没发出去再发", None)


def test_reopen_keeps_draft_when_no_sent_text(cfg, con):
    put_reply(con, status="unknown")
    actions.reopen(con, "r1")
    assert store.get_item(con, "r1")["draft"] == "草稿"


def test_reopen_only_for_unknown(cfg, con):
    put_reply(con, id_="o", status="open")
    put_reply(con, id_="s", status="sent")
    for i in ("o", "s"):
        assert actions.reopen(con, i) == {"ok": False, "error": "这条不用重发"}
        assert store.get_item(con, i)["ask"] is None
    assert actions.reopen(con, "nope")["ok"] is False


def test_auto_send_needs_autoreply_checks(cfg, con):
    """自动发只走自动回复的保险（recheck）；没有保险的自动发一律不发。"""
    all_ = auto_ready(cfg)
    put_reply(con)
    conn = FakeConn()
    r = actions.send(con, cfg, {"wecom": conn}, all_, "r1", None, auto=True, track=False)
    assert r["ok"] is False and conn.sent == [] and store.get_item(con, "r1")["status"] == "open"
    r = actions.send(con, cfg, {"wecom": conn}, all_, "r1", None, auto=True, track=False, recheck=lambda: "自动回复没开")
    assert r == {"ok": False, "error": "自动回复没开"} and conn.sent == []


def test_wrong_twice_is_refused(cfg, con):
    add_card(cfg, "a", level=1)
    all_ = cards.load_all(cfg.cards_dir)
    put_reply(con, status="sent", auto=1)
    assert actions.finish(con, all_, "r1", "wrong")["ok"] is True
    assert actions.finish(con, all_, "r1", "wrong") == {"ok": False, "error": "已经记过了"}
    assert outcomes(con) == ["corrected"]


def test_apply_track_does_not_overwrite_corrected(cfg, con):
    put_reply(con, status="sent")
    con.execute("update items set ext_id='m1', send_status='corrected' where id='r1'")
    con.commit()
    actions.apply_track(con, "r1", "m1", "success")
    assert store.get_item(con, "r1")["send_status"] == "corrected"
    actions.apply_track(con, "r1", "m1", "failed")
    it = store.get_item(con, "r1")
    assert (it["status"], it["send_status"]) == ("sent", "corrected")


def test_unknown_after_send_sets_default_ask(cfg, con):
    put_reply(con, id_="u")
    put_reply(con, id_="v")

    class U(FakeConn):
        def act(self, action, con_, item, text):
            return {"ok": False, "unknown": True, "error": "不确定"}

    class B(FakeConn):
        def act(self, action, con_, item, text):
            raise KeyboardInterrupt()

    actions.send(con, cfg, {"wecom": U()}, {}, "u", "x", track=False)
    with pytest.raises(KeyboardInterrupt):
        actions.send(con, cfg, {"wecom": B()}, {}, "v", "x", track=False)
    for i in ("u", "v"):
        it = store.get_item(con, i)
        assert (it["status"], it["ask"]) == ("unknown", "发送结果没确认，先去企微里看一眼")


def put_todo(con, id_="t1", title="开权限", action="给张三开采购菜单", card="a", status="open", kind="todo"):
    con.execute("insert into items(id,kind,card,title,action,status,updated_at) values(?,?,?,?,?,?,1)",
                (id_, kind, card, title, action, status))
    con.commit()


def test_edit_todo_saves_and_keeps_original(cfg, con):
    put_todo(con)
    r = actions.edit_todo(con, "t1", "  开采购权限  ", "给张三开采购和库存菜单")
    assert r == {"ok": True}
    it = store.get_item(con, "t1")
    assert (it["title"], it["action"]) == ("开采购权限", "给张三开采购和库存菜单")
    assert (it["orig_title"], it["orig_action"]) == ("开权限", "给张三开采购菜单")
    assert it["updated_at"] > 1
    actions.edit_todo(con, "t1", "再改一次", "又改了")           # 第二次编辑不覆盖最初的原值
    it = store.get_item(con, "t1")
    assert (it["title"], it["orig_title"], it["orig_action"]) == ("再改一次", "开权限", "给张三开采购菜单")


def test_edit_todo_validation(cfg, con):
    put_todo(con)
    put_todo(con, "t2", status="done")
    put_todo(con, "r1", kind="reply")
    assert actions.edit_todo(con, "t1", "   ", "x")["ok"] is False
    assert actions.edit_todo(con, "t1", "x" * 41, "x")["ok"] is False
    assert actions.edit_todo(con, "t1", "x" * 40, "y" * 500)["ok"] is True
    assert actions.edit_todo(con, "t1", "x", "y" * 501)["ok"] is False
    assert actions.edit_todo(con, "t1", None, "x")["ok"] is False
    assert actions.edit_todo(con, "t1", "x", 5)["ok"] is False
    assert actions.edit_todo(con, "t2", "改", "改") == {"ok": False, "error": "这条已经处理过了"}
    assert actions.edit_todo(con, "r1", "改", "改")["ok"] is False
    assert actions.edit_todo(con, "nope", "改", "改") == {"ok": False, "error": "找不到这条"}
    it = store.get_item(con, "t2")
    assert (it["title"], it["orig_title"]) == ("开权限", None)       # 被拒绝的不动
    it = store.get_item(con, "t1")
    assert it["title"] == "x" * 40 and it["action"] == "y" * 500      # 校验失败的也不动


def test_done_after_edit_records_edited(cfg, con):
    add_card(cfg, "a", level=1)
    all_ = cards.load_all(cfg.cards_dir)
    put_todo(con)
    actions.edit_todo(con, "t1", "开采购权限", "新内容")
    assert actions.finish(con, all_, "t1", "done") == {"ok": True}
    row = con.execute("select outcome, before, after from feedback").fetchone()
    assert tuple(row) == ("edited", "开权限\n给张三开采购菜单", "开采购权限\n新内容")
    assert perms.started(cfg, "a")            # 改过只记账，不收权


def test_done_without_edit_still_adopted(cfg, con):
    put_todo(con)
    actions.finish(con, {}, "t1", "done")
    assert outcomes(con) == ["adopted"]


def test_drop_after_edit_is_still_rejected(cfg, con):
    put_todo(con)
    actions.edit_todo(con, "t1", "改", "改")
    actions.finish(con, {}, "t1", "drop")
    assert outcomes(con) == ["rejected"]


def test_finish_loses_race_returns_already_handled(cfg, con, monkeypatch):
    put_todo(con)
    real = store.get_item
    calls = []

    def racy(c, item_id):
        row = real(c, item_id)
        if not calls:                       # 第一次读完，别处把它办掉了
            calls.append(1)
            c.execute("update items set status='dropped' where id=?", (item_id,))
            c.commit()                      # 别的连接已经提交了
        return row

    monkeypatch.setattr(store, "get_item", racy)
    assert actions.finish(con, {}, "t1", "done") == {"ok": False, "error": "这条已经处理过了"}
    assert outcomes(con) == [] and real(con, "t1")["status"] == "dropped"


def test_finish_feedback_uses_reread_item(cfg, con, monkeypatch):
    put_todo(con)
    actions.edit_todo(con, "t1", "改后", "改后内容")
    real = store.get_item
    calls = []

    def racy(c, item_id):
        row = real(c, item_id)
        if not calls:                       # 读完之后又被编辑了一次
            calls.append(1)
            c.execute("update items set title='最新标题', action='最新内容' where id=?", (item_id,))
        return row

    monkeypatch.setattr(store, "get_item", racy)
    actions.finish(con, {}, "t1", "done")
    row = con.execute("select outcome, after from feedback").fetchone()
    assert tuple(row) == ("edited", "最新标题\n最新内容")


def test_page_edit_button_has_fixed_id():
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "core" / "webui" / "index.html").read_text(encoding="utf-8")
    assert 'id="todo-edit-save"' in html
    assert "try {" in html.split("$('todo-edit-save').onclick")[1].split("$('dlg-reject-cancel')")[0]


def test_set_item_card(cfg, con):
    add_card(cfg, "a")
    all_ = cards.load_all(cfg.cards_dir)
    con.execute("insert into items(id,kind,card,hint,status,updated_at) values"
                "('t1','todo','','开权限','open',1),('t2','todo','','x','done',1)")
    assert actions.set_item_card(con, all_, "t1", "a") == {"ok": True}
    r = store.get_item(con, "t1")
    assert (r["card"], r["hint"]) == ("a", "")
    assert actions.set_item_card(con, all_, "t1", "") == {"ok": True}
    assert store.get_item(con, "t1")["card"] == ""
    assert actions.set_item_card(con, all_, "t1", "nope")["error"] == "没有这个技能"
    assert actions.set_item_card(con, all_, "t1", 3)["error"] == "请求格式不对"
    assert actions.set_item_card(con, all_, "t2", "a")["error"] == "这条已经处理过了"
    assert actions.set_item_card(con, all_, "zz", "a")["error"] == "找不到这条"


def test_set_item_card_rejects_unknown_and_marks_by_me(cfg, con):
    add_card(cfg, "a")
    all_ = cards.load_all(cfg.cards_dir)
    con.execute("insert into items(id,kind,card,status,updated_at) values('u1','reply','','unknown',1),"
                "('o1','reply','','open',1)")
    assert actions.set_item_card(con, all_, "u1", "a") == {"ok": False, "error": "结果还没确认，先确认再改"}
    assert store.get_item(con, "u1")["card"] == ""
    assert actions.set_item_card(con, all_, "o1", "a") == {"ok": True}
    assert store.get_item(con, "o1")["card_by_me"] == 1


def test_finish_clears_card_by_me(cfg, con):
    add_card(cfg, "a")
    all_ = cards.load_all(cfg.cards_dir)
    con.execute("insert into items(id,kind,card,status,updated_at,card_by_me) values('o1','todo','a','open',1,1)")
    con.commit()
    assert actions.finish(con, all_, "o1", "done")["ok"]
    assert store.get_item(con, "o1")["card_by_me"] == 0


def test_finish_done_works_on_archived_unknown(cfg, con):
    add_card(cfg, "a")
    all_ = cards.load_all(cfg.cards_dir)
    con.execute("insert into items(id,kind,card,status,auto,archived,updated_at) "
                "values('r1-a1','reply','a','unknown',1,1,1)")
    con.commit()
    assert actions.finish(con, all_, "r1-a1", "done")["ok"]
    assert store.get_item(con, "r1-a1")["status"] == "done"


def test_done_after_unfinished_plan_is_bypassed(cfg, con):
    put_todo(con)
    con.execute("insert into runs(item_id,card,status,plan,created_at,updated_at) "
                "values('t1','a','half','[{\"tool\":\"Bash\",\"input\":{}}]',1,1)")
    con.commit()
    assert actions.finish(con, {}, "t1", "done")["ok"]
    assert outcomes(con) == ["bypassed"]


def test_done_after_query_only_run_is_adopted(cfg, con):
    put_todo(con)
    con.execute("insert into runs(item_id,card,status,plan,created_at,updated_at) values('t1','a','ready','[]',1,1)")
    con.commit()
    actions.finish(con, {}, "t1", "done")
    assert outcomes(con) == ["adopted"]


def test_finish_blocked_while_run_active(cfg, con):
    add_card(cfg, "a", level=1)
    all_ = cards.load_all(cfg.cards_dir)
    con.execute("insert into items(id,kind,card,status) values('t1','todo','a','open')")
    con.execute("insert into runs(item_id,card,status,created_at,updated_at) values('t1','a','running',1,1)")
    con.commit()
    assert actions.finish(con, all_, "t1", "done") == {"ok": False, "error": "它正在办，等它办完再说"}
    assert actions.finish(con, all_, "t1", "drop")["ok"] is False
    assert store.get_item(con, "t1")["status"] == "open"


def test_finish_queued_run_goes_stale_running_blocks(cfg, con):
    add_card(cfg, "a", level=1)
    all_ = cards.load_all(cfg.cards_dir)
    con.execute("insert into items(id,kind,card,status) values('t1','todo','a','open'), ('t2','todo','a','open')")
    con.execute("insert into runs(item_id,card,status,created_at,updated_at) values('t1','a','queued',1,1)")
    con.execute("insert into runs(item_id,card,status,created_at,updated_at) values('t2','a','running',1,1)")
    con.commit()
    assert actions.finish(con, all_, "t1", "done") == {"ok": True}
    assert con.execute("select status from runs where item_id='t1'").fetchone()[0] == "stale"
    assert actions.finish(con, all_, "t2", "done")["ok"] is False


TOOLS_CARD = ("---\nname: a\ntitle: a\nlevel: 0\n"
              "tools: [Bash(x get *)=read, Bash(x set * *)=internal]\n---\n")


@pytest.mark.parametrize("runs, want", [
    ([], "bypassed"),                                     # 没让它办，本人自己办的
    ([("ready", "[]")], "adopted"),                       # 纯查询，它查好了
    ([("ready", '[{"tool":"Bash","input":{}}]')], "bypassed"),   # 拟好了写操作，没照办
    ([("rejected", "[]")], "bypassed"),
    ([("failed", "[]")], "bypassed"),
])
def test_done_on_tools_card_counts_only_query(cfg, con, runs, want):
    (cfg.cards_dir / "a.md").write_text(TOOLS_CARD, encoding="utf-8")
    all_ = cards.load_all(cfg.cards_dir)
    put_todo(con)
    for st, pl in runs:
        con.execute("insert into runs(item_id,card,status,plan,created_at,updated_at) values('t1','a',?,?,1,1)", (st, pl))
    con.commit()
    assert actions.finish(con, all_, "t1", "done")["ok"]
    assert outcomes(con) == [want]
