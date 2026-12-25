import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from core import store, web
from tests.helpers import FakeConn, add_card, add_msg, fake_llm


@pytest.fixture
def server(cfg, con):
    app = web.App(cfg, {"wecom": FakeConn()}, fake_llm({"reply": {"needed": False, "draft": "", "ask": "",
                                                                   "card": "", "hint": ""}, "todos": []}))
    srv = web.make_server(app, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", app
    srv.shutdown()


def call(base, path, body=None, origin=None):
    headers = {"Content-Type": "application/json"}
    if origin:
        headers["Origin"] = origin
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                 method="GET" if body is None else "POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}") if path.startswith("/api") else r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_page_and_items(server, con):
    base, _ = server
    code, html = call(base, "/")
    assert code == 200 and "me · 工作台" in html
    add_msg(con, content="key was_ak_abcdefgh1234")
    con.execute("insert into items(id,kind,source,conv,card,title,place,status,last_msg_time,created_at) "
                "values('t1','todo','wecom','p:internal_direct:张三','','开权限','来自 张三','open',1000,1000)")
    con.commit()
    code, d = call(base, "/api/items")
    it = d["items"][0]
    assert it["where"] == "来自 张三" and it["card"] == "" and "was_ak_••••••" in it["msgs"][0]["text"]
    assert set(d["state"]) == {"last_pull", "paused", "last_error", "profile_draft", "buyer_down", "asks", "notices", "counts", "mail", "meetings",
                               "user", "me", "guest", "ready", "settings", "settings_bad", "setup"}


def test_only_ai_completion_goes_to_done(server, con):
    from core import talk

    con.execute("delete from meta where k='migrated:ai_done'")   # 模拟老库第一次打开
    for name in ("completed", "old_done", "manual", "chat", "later_close", "failed", "dropped", "no_note"):
        status = "dropped" if name == "dropped" else "done"
        reason = "" if name == "manual" else "已处理"
        con.execute("insert into items(id,kind,status,closed_why,updated_at) values(?,'todo',?,?,10)",
                    (name, status, reason))
        if name == "chat":
            continue
        tid = con.execute("insert into talks(item_id,status,updated_at) values(?,?,?)",
                          (name, "failed" if name == "failed" else "idle", 9 if name == "later_close" else 10)).lastrowid
        if name != "no_note":
            talk.add_event(con, tid, "note", text="办完了，归到「已处理」" if name == "old_done" else "办完了，归到「办完」")
    con.commit()
    rows = call(server[0], "/api/items")[1]["items"]
    assert len(rows) == 8
    assert {r["id"] for r in rows if r["ai_done"]} == {"completed", "old_done"}


def test_drop_with_reason_records_feedback(server, con):
    base, _ = server
    con.execute("insert into items(id,kind,card,status) values('t1','todo','','open')")
    con.commit()
    assert call(base, "/api/items/t1/drop", {"reason": "不是我的事"}) == (200, {"ok": True})
    assert tuple(con.execute("select outcome, reason from feedback").fetchone()) == ("rejected", "不是我的事")


def test_foreign_origin_forbidden(server):
    base, _ = server
    assert call(base, "/api/pause", {}, origin="https://evil.example")[0] == 403


def test_cards_and_auto(server, cfg):
    base, _ = server
    add_card(cfg, "a", "答系统用法")
    code, d = call(base, "/api/cards")
    assert d["cards"][0]["name"] == "a" and d["cards"][0]["auto"] is False and "不是我的事" in d["reject_reasons"]
    assert call(base, "/api/cards/a/auto", {"on": True}) == (200, {"ok": True, "auto": True})
    assert call(base, "/api/cards")[1]["cards"][0]["auto"] is True
    assert call(base, "/api/cards/a/auto", {"on": "x"})[1]["ok"] is False


def test_unknown_route(server):
    base, _ = server
    assert call(base, "/api/nope")[0] == 404


def raw(base, path, method="POST", data=None, headers=None):
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_bad_host_forbidden(server):
    base, _ = server
    port = base.rsplit(":", 1)[1]
    assert raw(base, "/api/state", "GET", headers={"Host": f"evil.com:{port}"})[0] == 403
    assert raw(base, "/api/pause", data=b"{}", headers={"Host": f"evil.com:{port}",
                                                         "Content-Type": "application/json"})[0] == 403
    assert raw(base, "/api/state", "GET", headers={"Host": f"localhost:{port}"})[0] == 200


def test_post_content_type_415(server):
    base, _ = server
    assert raw(base, "/api/pause", data=b"{}", headers={"Content-Type": "text/plain"})[0] == 415
    assert raw(base, "/api/pause", data=b"{}")[0] == 415


def test_bad_body_400(server):
    base, _ = server
    h = {"Content-Type": "application/json"}
    for b in (b"{bad", b"[]"):
        assert raw(base, "/api/pause", data=b, headers=h) == (400, {"ok": False, "error": "请求格式不对"})


def test_body_too_large_413(server):
    base, _ = server
    code, _ = raw(base, "/api/pause", data=b"x" * (1024 * 1024 + 1), headers={"Content-Type": "application/json"})
    assert code == 413


def test_unexpected_error_500(server, monkeypatch):
    base, _ = server
    monkeypatch.setattr(web.actions, "set_card_auto", lambda *a: 1 / 0)
    code, d = call(base, "/api/cards/a/auto", {"on": True})
    assert (code, d) == (500, {"ok": False, "error": "出错了，稍后再试"})


def test_auto_rejects_number(server, cfg):
    base, _ = server
    add_card(cfg, "a", "x")
    assert call(base, "/api/cards/a/auto", {"on": 1})[1]["ok"] is False


def test_pull_when_paused(server):
    base, _ = server
    call(base, "/api/pause", {})
    assert call(base, "/api/pull", {}) == (200, {"ok": False, "error": "已暂停"})


def test_reopen_route(server, con):
    base, _ = server
    con.execute("insert into items(id,kind,source,status,draft,sent_text) values('r1','reply','wecom','unknown','a','b')")
    con.execute("insert into items(id,kind,source,status) values('r2','reply','wecom','sent')")
    con.commit()
    assert call(base, "/api/items/r1/reopen", {}) == (200, {"ok": True})
    row = con.execute("select status, draft from items where id='r1'").fetchone()
    assert (row["status"], row["draft"]) == ("open", "b")
    assert call(base, "/api/items/r2/reopen", {}) == (200, {"ok": False, "error": "这条不用重发"})
    assert call(base, "/api/items/nope/reopen", {})[0] == 404


def test_unknown_items_listed_first(server, con):
    base, _ = server
    con.execute("insert into items(id,kind,source,conv,status,last_msg_time) values('a','reply','wecom','c','sent',9000)")
    con.execute("insert into items(id,kind,source,conv,status,last_msg_time) values('b','reply','wecom','c','unknown',1000)")
    con.commit()
    assert [i["id"] for i in call(base, "/api/items")[1]["items"]] == ["b", "a"]


def test_page_has_unknown_buttons(server):
    base, _ = server
    html = call(base, "/")[1]
    assert "-confirm-sent" in html and "-reopen" in html


def test_cards_api_reports_bad_cards(server, cfg):
    base, _ = server
    add_card(cfg, "a", "好卡")
    (cfg.cards_dir / "bad.md").write_text("没有头", encoding="utf-8")
    code, d = call(base, "/api/cards")
    assert code == 200 and [c["name"] for c in d["cards"]] == ["a"]
    assert len(d["errors"]) == 1 and d["errors"][0].startswith("技能 bad.md 写错了：")


def test_pull_passes_card_errors(server, cfg, monkeypatch):
    base, _ = server
    got = {}
    done = threading.Event()

    def fake(cfg_, conns, cards, llm, log=None, now=None, card_errors=()):
        got["errors"] = list(card_errors)
        done.set()

    monkeypatch.setattr(web.pipeline, "run_pull", fake)
    (cfg.cards_dir / "bad.md").write_text("没有头", encoding="utf-8")
    assert call(base, "/api/pull", {}) == (200, {"ok": True})
    assert done.wait(3) and got["errors"][0].startswith("技能 bad.md 写错了")


def _sock_exchange(base, payload, shutdown_write=True):
    import socket
    host, port = base.replace("http://", "").split(":")
    s = socket.create_connection((host, int(port)), timeout=5)
    s.sendall(payload)
    if shutdown_write:
        s.shutdown(socket.SHUT_WR)
    data = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    s.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body or b"{}")


def test_bad_content_length_400(server):
    base, _ = server
    port = base.rsplit(":", 1)[1]
    for cl in ("abc", "-5"):
        p = (f"POST /api/pause HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
             f"Content-Length: {cl}\r\n\r\n{{}}").encode()
        assert _sock_exchange(base, p) == (400, {"ok": False, "error": "请求格式不对"})


def test_oversize_body_with_short_read_does_not_hang(server):
    base, _ = server
    port = base.rsplit(":", 1)[1]
    p = (f"POST /api/pause HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
         f"Content-Length: {5 * 1024 * 1024}\r\n\r\nxxxx").encode()
    assert _sock_exchange(base, p)[0] == 413


def test_handler_has_socket_timeout():
    assert web.make_handler(object()).timeout == 15


def test_get_exception_returns_500_json(server, monkeypatch):
    base, _ = server
    monkeypatch.setattr(web, "items_json", lambda *a: 1 / 0)
    assert call(base, "/api/items") == (500, {"ok": False, "error": "出错了，稍后再试"})


def test_deeply_nested_body_is_400(server):
    base, _ = server
    code, d = raw(base, "/api/pause", data=b"[" * 200000, headers={"Content-Type": "application/json"})
    assert (code, d) == (400, {"ok": False, "error": "请求格式不对"})


def test_send_text_must_be_string_or_null(server, con):
    base, _ = server
    con.execute("insert into items(id,kind,source,to_name,draft,status) values('r1','reply','wecom','甲','草稿','open')")
    con.commit()
    assert call(base, "/api/items/r1/send", {"text": 123}) == (400, {"ok": False, "error": "请求格式不对"})
    assert call(base, "/api/items/r1/send", {"text": None}) == (200, {"ok": False, "error": "回复是空的"})
    assert call(base, "/api/items/r1/send", {}) == (200, {"ok": False, "error": "回复是空的"})
    assert con.execute("select status from items where id='r1'").fetchone()[0] == "open"


def test_page_has_default_unknown_ask(server):
    base, _ = server
    assert "发送结果没确认，先去${app(i)}里看一眼" in call(base, "/")[1]


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def fetch(base, path):
    req = urllib.request.Request(base + path)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers.get("Content-Type"), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type"), e.read()


def test_media_route(server, cfg):
    base, _ = server
    d = cfg.data_dir / "media"
    d.mkdir(parents=True)
    (d / "0123456789abcdef.png").write_bytes(PNG)
    (d / "fedcba9876543210.jpg").write_bytes(b"\xff\xd8\xff")
    (cfg.data_dir / "secret.png").write_bytes(b"x")
    assert fetch(base, "/media/0123456789abcdef.png") == (200, "image/png", PNG)
    assert fetch(base, "/media/fedcba9876543210.jpg")[:2] == (200, "image/jpeg")
    assert fetch(base, "/media/aaaaaaaaaaaaaaaa.gif")[0] == 404                 # 合法名字但没有这个文件
    for bad in ["../secret.png", "..%2Fsecret.png", "%2e%2e/secret.png", "0123456789abcdef.svg",
                "0123456789ABCDEF.png", "0123456789abcde.png", "0123456789abcdef.png/x", "0123456789abcdef.png%00", ""]:
        assert fetch(base, "/media/" + bad)[0] == 404, bad


def test_media_route_host_check(server, cfg):
    base, _ = server
    d = cfg.data_dir / "media"
    d.mkdir(parents=True)
    (d / "0123456789abcdef.png").write_bytes(PNG)
    req = urllib.request.Request(base + "/media/0123456789abcdef.png", headers={"Host": "evil.example"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 403


def test_items_json_image_field(server, con, cfg):
    base, _ = server
    d = cfg.data_dir / "media"
    d.mkdir(parents=True)
    url = "https://www.example.com/static-cf/qywechat/conversation_chat/a.png"
    cfg.wecom["media_prefix"] = "https://www.example.com/static-cf/qywechat/conversation_chat/"
    import hashlib
    name = hashlib.sha1(url.encode()).hexdigest()[:16] + ".png"
    add_msg(con, content=url, msg_type="image", t=1000)
    add_msg(con, content=url + "2", msg_type="image", t=1001)       # 没下载过
    con.execute("insert into items(id,kind,source,conv,card,title,place,status,last_msg_time,created_at) "
                "values('t1','todo','wecom','p:internal_direct:张三','','x','y','open',1001,1000)")
    con.commit()
    assert "image" not in call(base, "/api/items")[1]["items"][0]["msgs"][0]
    (d / name).write_bytes(PNG)
    msgs = call(base, "/api/items")[1]["items"][0]["msgs"]
    assert msgs[0]["image"] == "/media/" + name and msgs[0]["text"] == "[图片]"
    assert "image" not in msgs[1] and msgs[1]["text"] == "[图片]"


def test_edit_endpoint(server, con):
    base, _ = server
    con.execute("insert into items(id,kind,card,title,action,status) values('t1','todo','','开权限','给张三开','open')")
    con.commit()
    assert call(base, "/api/items/t1/edit", {"title": "开采购权限", "action": "新内容"}) == (200, {"ok": True})
    it = con.execute("select title, action, orig_title from items where id='t1'").fetchone()
    assert tuple(it) == ("开采购权限", "新内容", "开权限")
    assert call(base, "/api/items/t1/edit", {"title": 1, "action": "x"})[0] == 400
    assert call(base, "/api/items/t1/edit", {"title": "x"})[0] == 400
    assert call(base, "/api/items/t1/edit", {"title": "", "action": "x"}) == (200, {"ok": False, "error": "标题不能为空"})
    assert call(base, "/api/items/nope/edit", {"title": "x", "action": "y"})[0] == 404
    assert call(base, "/api/items/t1/edit", {"title": "x", "action": "y"}, origin="https://evil.example")[0] == 403
    assert call(base, "/api/items")[1]["items"][0]["title"] == "开采购权限"


def test_proposals_api(server, con, cfg):
    from core import proposals
    base, _ = server
    add_card(cfg, "a")
    pid = proposals.add(con, "rule", "a", "不承诺日期", {"rule": "不承诺日期", "why": "x"}, key="k")
    con.commit()
    code, d = call(base, "/api/proposals")
    assert code == 200 and d["proposals"][0]["id"] == pid and d["proposals"][0]["body"]["rule"] == "不承诺日期"
    assert call(base, f"/api/proposals/{pid}/accept", {}) == (200, {"ok": True})
    assert call(base, f"/api/proposals/{pid}/reject", {})[1]["ok"] is False
    assert call(base, "/api/proposals/p-rule-0000000000/accept", {})[0] == 404


def test_item_card_api(server, con, cfg):
    base, _ = server
    add_card(cfg, "a")
    con.execute("insert into items(id,kind,card,hint,status) values('t1','todo','','x','open')")
    con.commit()
    assert call(base, "/api/items/t1/card", {"card": "a"}) == (200, {"ok": True})
    assert call(base, "/api/items/t1/card", {"card": 3})[0] == 400
    assert call(base, "/api/items/zz/card", {"card": "a"})[0] == 404


def test_cards_api_has_body_unsorted_and_switch(server, con, cfg):
    base, _ = server
    add_card(cfg, "a")
    con.execute("insert into items(id,kind,card,hint,status,created_at) values('t1','todo','','x','open',?)",
                (int(time.time()),))
    con.commit()
    d = call(base, "/api/cards")[1]
    assert "先给入口" in d["cards"][0]["body"]
    assert d["unsorted"] == 1


def test_items_json_whitelist(server, con):
    base, _ = server
    con.execute("insert into items(id,kind,status,ext_id,conv,title,last_msg_time,created_at,updated_at) "
                "values('t1','todo','open','E9','p:x:y','标题',1,1,5)")
    con.commit()
    it = call(base, "/api/items")[1]["items"][0]
    assert "ext_id" not in it and "conv" not in it
    assert it["title"] == "标题" and it["updated_at"] == 5 and "msgs" in it and "where" in it
    assert it["link"] == ""


def test_items_json_link_only_http(server, con):
    base, _ = server
    for i, link in enumerate(("https://pj.example.com/project/#/team/T/task/X", "javascript:alert(1)")):
        con.execute("insert into items(id,kind,status,conv,title,link,last_msg_time,created_at,updated_at) "
                    "values(?,'todo','open','p:x:y','标题',?,1,1,?)", (f"t{i}", link, 5 - i))
    con.commit()
    got = {it["id"]: it["link"] for it in call(base, "/api/items")[1]["items"]}
    assert got == {"t0": "https://pj.example.com/project/#/team/T/task/X", "t1": ""}


def test_page_has_stable_ids(server):
    base, _ = server
    html = call(base, "/")[1]
    for i in ("sync-now", "sync-toggle", "open-settings", "tab-memory", "tab-cards", "detail", "detail-context", "detail-talk", "talk-text",
              "talk-send", "talk-stop", "dlg-merge", "dlg-source", "memory-list", "cards-list", "pending-list", "auto-list",
              "tab-replies", "tab-todos", "more-menu", "conv-list", "thread", "thread-card", "reply-text", "thread-back",
              "dlg-reject", "reject-not-mine", "reject-done", "reject-misread", "reject-no-reply",
              "dlg-reject-submit", "dlg-reject-cancel",
              "dlg-todo", "todo-edit-title", "todo-edit-action", "todo-edit-card", "todo-edit-save", "todo-edit-cancel",
              "dlg-settings", "settings-back", "settings-close", "set-account", "set-engine", "set-sites", "set-rules", "set-perms", "set-schedules",
              "account-bff-edit", "account-was-edit", "mail-edit", "mail-enabled", "rules-save", "grants-list", "reply-more", "done-more",
              "waiting-list", "dlg-archive", "open-archive", "dlg-memory", "memory-edit-save", "memory-edit-cancel", "memory-edit-got", "memory-edit-drop", "mem-remember-text", "mem-remember-submit",
              "open-report", "dlg-report", "dlg-report-text", "dlg-report-close"):
        assert f'id="{i}"' in html, i
    for a in ("prop-accept", "prop-reject", "-confirm-sent", "-reopen", "-wrong", "/api/proposals", "/card",
              "/api/memory", "waitRow", "renderMemory", "/api/report"):
        assert a in html, a


def test_retired_rule_filter_is_absent_and_todos_can_toggle(server, cfg):
    from core import settings
    base, _ = server
    settings.path(cfg).write_text('{"only":true,"auto":"on"}')
    html = call(base, "/")[1]
    assert "auto-only" not in html and "只管规则里的" not in html
    d = call(base, "/api/settings")[1]
    assert "only" not in d["caps"] and "only" not in d["sections"]["rules"]
    assert "only" not in call(base, "/api/auto")[1]
    assert not call(base, "/api/settings/cap", {"name": "only", "on": True})[1]["ok"]
    for on in (False, True):
        assert call(base, "/api/settings/cap", {"name": "todos", "on": on})[1]["ok"]
        s = call(base, "/api/state")[1]["settings"]
        assert s["auto"] == "on" and "only" not in s["caps"]
        assert s["caps"]["todos"] == {"on": on, "locked": False, "why": ""}


def test_settings_in_one_read(server, cfg):
    """设置弹框里的每一类，一次读全；和各自的接口一样，不带密钥。"""
    from core import settings
    base, _ = server
    code, d = call(base, "/api/settings")
    assert code == 200 and set(d["sections"]) == {"account", "engine", "sites", "rules", "perms", "schedules"}
    html = call(base, "/")[1]
    assert all(f"{{id: '{k}'" in html and f'id="set-{k}"' in html for k in d["sections"])   # 接口、左栏、内容三处同名
    s = d["sections"]
    assert s["rules"] == call(base, "/api/rules")[1] and s["schedules"] == call(base, "/api/schedules")[1]
    assert s["perms"]["grants"] == call(base, "/api/grants")[1]["grants"] and "only" not in s["perms"]["caps"]
    assert s["account"]["mail"] is None and "caps" in d and "auto" in d                      # 没接邮箱；原来的字段还在
    assert "bff-test" not in json.dumps(d) and "was_ak_test" not in json.dumps(d)
    assert d["bad"] == [] == call(base, "/api/state")[1]["settings_bad"]
    settings.update(cfg, auto="off", auto_why="连着两条没发出去", setup="engine")
    assert call(base, "/api/state")[1]["settings_bad"] == ["engine", "rules"]


def test_cards_api_unsorted_counts_only_unfinished(server, con, cfg):
    base, _ = server
    now = int(time.time())
    con.execute("insert into items(id,kind,card,hint,status,created_at) values"
                "('a1','todo','','x','open',?),('a2','todo','','x','done',?),('a3','todo','','x','dropped',?),"
                "('a4','reply','','x','unknown',?)", (now, now, now, now))
    con.commit()
    assert call(base, "/api/cards")[1]["unsorted"] == 2


def test_page_details_second_batch(server):
    base, _ = server
    html = call(base, "/")[1]
    assert 'id="dlg-todo-log"' in html and "dlg-todo-log" in html.split("function openTodo")[1].split("function openReject")[0]
    assert "dlg-send" not in html                                                # 回复改成在对话里直接发
    assert "card:" in html.split("['todo-edit-title'")[1].split("todo-edit-cancel")[0]
    assert "这条已经变了，刷新一下" in html
    for t in ("已写进技能", "新技能建好了", "已放权"):
        assert t in html
    auto = html.split("function autoState")[1].split("/* ---------- 弹框")[0]
    assert "send_status !== 'failed'" in auto and "没发出" in auto and "'done'" in auto


def test_page_send_uses_draft_and_ack_button(server):
    base, _ = server
    html = call(base, "/")[1]
    send = html.split("if (act === 'send')")[1].split("if (act === 'copy')")[0]
    assert "S.drafts[id]" in send and "sendText" in send
    assert "-ack" in html and "data-act=\"done\"" in html.split("function renderAuto")[1].split("/* ---------- 弹框")[0]
    head = html.split("$('thread-head').addEventListener('change'")[1].split("});")[0]
    assert "changeCard" in head                                                  # 对话头部的技能下拉直接改挂
    assert "/api/items/${enc(id)}/msgs" in html and "location.hash" in html


def test_web_finish_follow_up_closes_commitment(server, con, cfg):
    from core import memory
    base, _ = server
    c = memory.add_commitment(cfg, "王五", "排期后同步", "2026-11-01", "mine", "s", "2026-10-30")
    assert memory.follow_ups(con, cfg, 1796000000) == 1
    assert call(base, f"/api/items/m-{c.name}/done", {}) == (200, {"ok": True})
    assert memory.load_all(cfg)[c.name].meta["status"] == "done"


def test_memory_api(server, cfg):
    from core import memory
    base, _ = server
    memory.add_commitment(cfg, "王五", "排期后同步", "2026-01-01", "mine", "s", "2025-12-30")
    d = call(base, "/api/memory")[1]
    c = d["commitments"][0]
    assert c["overdue"] is True and "path" not in c
    code, r = call(base, "/api/memory", {"text": "报价单导出在右上角"})
    assert r["ok"] is True
    assert call(base, "/api/memory")[1]["facts"][0]["body"].strip() == "报价单导出在右上角"
    assert call(base, f"/api/memory/{c['name']}/done", {}) == (200, {"ok": True})
    assert call(base, "/api/memory")[1]["commitments"] == []
    assert call(base, f"/api/memory/{r['name']}/delete", {}) == (200, {"ok": True})
    assert call(base, "/api/memory/nope/delete", {})[0] == 404
    assert call(base, "/api/memory", {"text": ""})[1]["ok"] is False


def test_memory_api_rejects_bad_input(server):
    base, _ = server
    assert call(base, "/api/memory", {"text": "x" * 201})[1]["ok"] is False
    assert call(base, "/api/memory", {"text": 3})[1]["ok"] is False
    assert call(base, "/api/memory/a.b/done", {})[0] == 404


def test_web_memory_done_closes_follow_up(server, con, cfg):
    from core import memory
    base, _ = server
    c = memory.add_commitment(cfg, "王五", "排期后同步", "2026-11-01", "mine", "s", "2026-10-30")
    assert memory.follow_ups(con, cfg, 1796000000) == 1
    assert call(base, f"/api/memory/{c.name}/done", {}) == (200, {"ok": True})
    assert con.execute("select status from items where id=?", (f"m-{c.name}",)).fetchone()[0] == "done"


def test_cards_api_unsorted_skips_memory_follow_ups(server, con):
    base, _ = server
    now = int(time.time())
    con.execute("insert into items(id,kind,source,card,hint,status,created_at) values"
                "('a1','todo','wecom','','x','open',?),('m-x','todo','memory','','跟进','open',?)", (now, now))
    con.commit()
    assert call(base, "/api/cards")[1]["unsorted"] == 1


def test_memory_api_accepts_dotted_name(server, cfg):
    from core import memory
    base, _ = server
    memory.save(cfg, memory.Mem(name="cc.note", type="user", description="d", meta={}, body="b\n"))
    assert call(base, "/api/memory/cc.note/delete", {}) == (200, {"ok": True})
    assert call(base, "/api/memory/MEMORY/delete", {})[0] == 404


def test_page_memory_dialog_not_redrawn_when_unchanged(server):
    base, _ = server
    html = call(base, "/")[1]
    assert "memShown" in html


def test_report_api(server, con):
    from core import report
    base, _ = server
    assert call(base, "/api/report") == (200, {"text": "", "at": 0})
    report.save(con, "# 11-30 日报\n正文", 1796000000)
    assert call(base, "/api/report") == (200, {"text": "# 11-30 日报\n正文", "at": 1796000000})


def _app_server(cfg, conns):
    app = web.App(cfg, conns, fake_llm({}))
    srv = web.make_server(app, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_cards_api_buyer_url_only_when_buyer_configured(cfg):
    from core.connectors.buyer import Buyer
    cfg.extra = {"buyer": {"url": "http://127.0.0.1:8790/"}}
    srv, base = _app_server(cfg, {"wecom": FakeConn(), "buyer": Buyer(cfg, http=lambda *a: "[]")})
    try:
        assert call(base, "/api/cards")[1]["buyer_url"] == "http://127.0.0.1:8790"
    finally:
        srv.shutdown()
    cfg.extra = {"buyer": {"url": "javascript:alert(1)"}}
    srv, base = _app_server(cfg, {"buyer": Buyer(cfg, http=lambda *a: "[]")})
    try:
        assert call(base, "/api/cards")[1]["buyer_url"] == ""
    finally:
        srv.shutdown()


def test_cards_api_no_buyer_url_without_buyer(server):
    base, _ = server
    assert call(base, "/api/cards")[1]["buyer_url"] == ""


def test_page_has_open_buyer_button(server):
    base, _ = server
    html = call(base, "/")[1]
    assert "-open-buyer" in html and "buyer_url" in html and "8790" not in html


def test_cards_api_marks_team_cards_and_auto(server, cfg, team_dir):
    from tests.helpers import add_team_card
    base, _ = server
    add_card(cfg, "a")
    add_team_card(team_dir, "shared-one")
    cs = {c["name"]: c for c in call(base, "/api/cards")[1]["cards"]}
    assert cs["a"]["team"] is False and cs["shared-one"]["team"] is True and cs["shared-one"]["auto"] is False
    assert call(base, "/api/cards/shared-one/auto", {"on": True}) == (200, {"ok": True, "auto": True})
    cs = {c["name"]: c for c in call(base, "/api/cards")[1]["cards"]}
    assert cs["shared-one"]["team"] is True and cs["shared-one"]["auto"] is True   # 放权只是规则，团队技能不用复制


def test_page_has_team_tag(server):
    base, _ = server
    assert '-team">团队</span>' in call(base, "/")[1]


def test_state_profile_draft_and_inherit_page(server, cfg):
    base, _ = server
    assert call(base, "/api/state")[1]["profile_draft"] is False
    (cfg.home / "profile.draft.md").write_text("# 草稿", encoding="utf-8")
    assert call(base, "/api/state")[1]["profile_draft"] is True
    assert call(base, "/api/items")[1]["state"]["profile_draft"] is True
    html = call(base, "/")[1]
    assert "inherit" in html and "用这个技能" in html and "已用上" in html and 'id="profile-draft-hint"' in html


def test_cards_api_unsorted_skips_buyer(server, con):
    base, _ = server
    now = int(time.time())
    con.execute("insert into items(id,kind,source,card,hint,status,created_at) values"
                "('a1','todo','wecom','','x','open',?),('b-ask-1','todo','buyer','','回答采购数字人','open',?)", (now, now))
    con.commit()
    assert call(base, "/api/cards")[1]["unsorted"] == 1


def test_state_buyer_down(server, con):
    from core import store
    base, app = server
    app.cfg.sources = ["wecom", "buyer"]
    assert call(base, "/api/state")[1]["buyer_down"] is False
    store.meta_set(con, "buyer:down", "1")
    con.commit()
    assert call(base, "/api/state")[1]["buyer_down"] is True
    assert call(base, "/api/items")[1]["state"]["buyer_down"] is True
    html = call(base, "/")[1]
    assert 'id="buyer-down"' in html and "buyer_down" in html and "examples_n" in html


BUYER_CARD = ("---\nname: buyer-answer\ntitle: 回答采购数字人\nlevel: 0\nhints: [回答采购数字人]\n"
              "tools: [mcp__digital-buyer__db_answer_ask=external]\n---\n")
STEP = {"tool": "mcp__digital-buyer__db_answer_ask", "input": {"ticket_id": 3, "ask_id": 9, "answer": "A"}, "desc": "答"}


def ready(cfg, con):
    cfg.sources = ["wecom", "buyer"]   # 例子是采购数字人的事项：启用这个来源
    (cfg.cards_dir / "buyer-answer.md").write_text(BUYER_CARD, encoding="utf-8")
    con.execute("insert into items(id,kind,source,conv,card,title,status,created_at) "
                "values('b-ask-9','todo','buyer','b:3','buyer-answer','问','open',1)")
    rid = con.execute("insert into runs(item_id,card,status,plan,summary,created_at,updated_at) "
                      "values('b-ask-9','buyer-answer','ready',?, '按 A 报',1,1)", (json.dumps([STEP]),)).lastrowid
    con.commit()
    return rid


class Waker:
    def __init__(self):
        self.n = 0

    def wake(self):
        self.n += 1


def test_disabled_source_items_hidden(cfg, con):
    """配置里没启用的来源（比如停用了采购数字人），它的事项不显示、不报"没开"。"""
    cfg.sources = ["wecom"]
    for i, src in (("b-ask-1", "buyer"), ("w1", "wecom"), ("m-x", "memory")):
        con.execute("insert into items(id,kind,source,conv,title,status,created_at) values(?,?,?,?,?,?,1)",
                    (i, "todo", src, "c", "t", "open"))
    store.meta_set(con, "buyer:down", "1")
    con.commit()
    assert {i["id"] for i in web.items_json(con, cfg)} == {"w1", "m-x"}
    assert web.state_json(con, cfg)["buyer_down"] is False
    cfg.sources = ["wecom", "buyer"]
    assert {i["id"] for i in web.items_json(con, cfg)} == {"b-ask-1", "w1", "m-x"}
    assert web.state_json(con, cfg)["buyer_down"] is True


def test_item_msgs_api(server, con):
    base, _ = server
    for t in range(1, 46):
        add_msg(con, content=f"第{t}条", t=t, inbound=0 if t == 44 else 1)
    add_msg(con, conv="p:internal_direct:李四", sender="李四", content="别的会话", t=50)
    con.execute("insert into items(id,kind,source,conv,title,status,last_msg_time,created_at) "
                "values('r1','reply','wecom','p:internal_direct:张三','张三','open',30,30)")
    con.commit()
    code, d = call(base, "/api/items/r1/msgs")
    msgs = d["msgs"]
    assert code == 200 and len(msgs) == 40
    assert [m["text"] for m in msgs[:1] + msgs[-1:]] == ["第6条", "第45条"]   # 升序，last_msg_time 之后的也带上
    assert [m["t"] for m in msgs] == sorted(m["t"] for m in msgs)
    assert msgs[-2]["mine"] is True and msgs[-2]["who"] == "我"
    assert all(m["text"] != "别的会话" for m in msgs)
    assert call(base, "/api/items/nope/msgs")[0] == 404


def test_memory_edit_and_accept_with_text(server, con, cfg):
    from core import memory, proposals
    base, _ = server
    m = memory.add_fact(cfg, "旧话", "s", "2026-12-01")
    assert call(base, f"/api/memory/{m.name}/edit", {"text": "新话"}) == (200, {"ok": True})
    assert call(base, "/api/memory")[1]["facts"][0]["body"].strip() == "新话"
    assert call(base, "/api/memory/nope/edit", {"text": "x"})[0] == 404
    pid = proposals.add(con, "fact", "", "错的", {"fact": "错的"}, key="错的")
    con.commit()
    assert call(base, f"/api/proposals/{pid}/accept", {"text": 3})[0] == 400
    assert call(base, f"/api/proposals/{pid}/accept", {"text": " "})[1]["ok"] is False
    assert call(base, f"/api/proposals/{pid}/accept", {"text": "对的"})[1]["ok"] is True
    assert "对的" in [f["body"].strip() for f in call(base, "/api/memory")[1]["facts"]]


def test_replied_needs_my_own_words(con, cfg):
    """已回：真有本人的话才算；判断不用回而关掉的、又被问起待回的都不算。"""
    add_msg(con, conv="p:internal_direct:甲", content="在吗", t=10)
    add_msg(con, conv="p:internal_direct:甲", content="在", t=20, inbound=0)
    add_msg(con, conv="p:internal_direct:甲", content="后面又说的", t=30, inbound=0)
    add_msg(con, conv="p:internal_direct:乙", content="收到", t=10)
    for i, conv, st, sent, arch in (("a", "甲", "answered", None, 0), ("b", "乙", "answered", None, 0), ("c", "丙", "sent", "已发的稿", 0),
                                    ("d", "丁", "sent", "自动发的", 1), ("e", "甲", "open", None, 0), ("f", "甲", "dropped", None, 0)):
        con.execute("insert into items(id,kind,source,conv,title,status,sent_text,archived,last_msg_time,updated_at,created_at) "
                    "values(?,'reply','wecom',?,?,?,?,?,10,99,1)", (i, "p:internal_direct:" + conv, conv, st, sent, arch))
    con.commit()
    got = {i["id"]: i["replied"] for i in web.items_json(con, cfg)}
    assert got == {"a": {"text": "在", "t": 20}, "b": None, "c": {"text": "已发的稿", "t": 99},
                   "d": {"text": "自动发的", "t": 99}, "e": None, "f": None}


def test_state_hands_notices_to_workbench(server, cfg, con):
    from core import notify
    base, _ = server
    assert call(base, "/api/state")[1]["notices"] == []
    assert notify.client_on(con) is False                    # 普通页面来问不算工作台开着
    call(base, "/api/state?client=1")
    assert notify.client_on(con) is True
    assert notify.send(cfg, "要你拍板", "张三：发不发", con=con, item="r1", runner=lambda *a, **k: 1 / 0, kind="ask") is True
    n = call(base, "/api/state?client=1")[1]["notices"]
    assert [(x["title"], x["item_id"]) for x in n] == [("要你拍板", "r1")]


def test_go_uploads_parsing():
    import base64
    ok = base64.b64encode(b"png").decode()
    assert web.uploads(None) == [] and web.uploads([{"name": "a.png", "data": ok}]) == [("a.png", b"png")]
    assert web.uploads("x") is None and web.uploads([{"name": "a", "data": "@@"}]) is None
    assert "最多" in web.uploads([{"name": "a", "data": ok}] * 10)
    assert "空" in web.uploads([{"name": "a", "data": ""}])


def test_go_with_files_passes_to_talks(server, monkeypatch):
    import base64
    base, app = server
    got = []
    monkeypatch.setattr(app.talks, "start", lambda item_id, text, files=None: got.append((item_id, text, files)) or {"ok": True, "talk_id": 1})
    big = base64.b64encode(b"x" * (2 * 1024 * 1024)).decode()   # 超过普通接口的 1MB，去办允许
    st, r = call(base, "/api/items/t1/go", {"text": "看图", "files": [{"name": "a.png", "data": big}]})
    assert st == 200 and r["ok"] and got[0][:2] == ("t1", "看图") and got[0][2][0][0] == "a.png"
    st, r = call(base, "/api/items/t1/go", {"text": "x"})
    assert st == 200 and got[1] == ("t1", "x", None)
    st, r = call(base, "/api/items/t1/go", {"files": [{"name": "a", "data": "@@"}]})
    assert st == 400


def test_auto_channels_in_settings_and_log(server, cfg, monkeypatch):
    base, _ = server
    assert call(base, "/api/auto")[1]["external"] is False
    monkeypatch.setitem(cfg.wecom, "external_auto_reply", True)
    assert call(base, "/api/auto")[1]["external"] is True
    assert call(base, "/api/settings")[1]["sections"]["rules"]["external"] is True
    assert 'id="auto-scope"' in call(base, "/")[1]
