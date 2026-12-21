import json

from core import store
from core.connectors import build
from core.connectors.base import RISK_EXTERNAL, RISK_INTERNAL
from core.connectors.wecom import Wecom
from tests.helpers import add_msg


def archive_payload(records):
    return json.dumps({"data": {"result": {"data": {"chat_records": records}}}})


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes      # 函数 (method, url, body) -> str，或者直接 raise
        self.calls = []

    def __call__(self, method, url, headers, body=None, timeout=30):
        self.calls.append({"method": method, "url": url, "headers": headers, "body": body})
        return self.routes(method, url, body)


REC = {"from": "张三", "to": "爱丽丝", "msg_time": 1000, "msg_type": "text", "content": "在吗", "from_openid": "E1"}


def test_pull_stores_dedupes_and_reports(cfg, con):
    def routes(method, url, body):
        if body["id"] == 61:
            return archive_payload([REC])
        raise RuntimeError("HTTP Error 404: Not Found")

    w = Wecom(cfg, http=FakeHttp(routes))
    errs = w.pull(con, now=5000, log=lambda *_: None)
    w.pull(con, now=5100, log=lambda *_: None)
    row = con.execute("select * from messages").fetchone()
    assert con.execute("select count(*) from messages").fetchone()[0] == 1
    assert (row["source"], row["channel"], row["conv"], row["inbound"], row["sender_no"]) == (
        "wecom", "internal_direct", "p:internal_direct:张三", 1, "E1")
    assert len(errs) == 1 and "#59" in errs[0]
    assert store.meta_get(con, "wecom:cursor:61") == "5100"
    assert w.explain(errs) == "连不上公司内网，VPN 可能断了，连上后自动补拉"


def test_bearer_from_creds(cfg, con):
    http = FakeHttp(lambda m, u, b: archive_payload([]))
    Wecom(cfg, http=http).pull(con, now=100000, log=lambda *_: None)
    assert http.calls[0]["headers"]["Authorization"] == "Bearer bff-test"
    assert http.calls[0]["body"]["args"]["msg_time_begin"] == 100000 - 4 * 3600 - 600


def test_group_at_me(cfg):
    w = Wecom(cfg, http=None)
    m = w.to_message(59, {"from": "李四", "room_id": "R1", "msg_time": 1, "msg_type": "text", "content": "@爱丽丝 看下"})
    assert (m["conv"], m["at_me"], m["channel"]) == ("g:R1", 1, "internal_group")
    mine = w.to_message(61, {"from": "爱丽丝", "to": "张三", "msg_time": 2, "msg_type": "text", "content": "好"})
    assert (mine["conv"], mine["inbound"]) == ("p:internal_direct:张三", 0)


def test_label_and_reply_to(cfg, con):
    w = Wecom(cfg, http=None)
    add_msg(con, conv="g:R1", sender="李四", channel="internal_group", content="@爱丽丝 看下", at_me=1)
    rows = con.execute("select * from messages").fetchall()
    assert w.label("g:R1", "internal_group", rows) == ("群（李四等）", "内部群 · @我")
    assert w.label("p:internal_direct:张三", "internal_direct", []) == ("张三", "私聊")
    assert w.reply_to("p:internal_direct:张三", "internal_direct", "张三") == "张三"
    assert w.reply_to("g:R1", "internal_group", "群") == ""
    assert w.risk("send_text", {"channel": "internal_direct"}) == RISK_INTERNAL
    assert w.risk("send_text", {"channel": "external_direct"}) == RISK_EXTERNAL


ITEM = {"conv": "p:internal_direct:张三", "to_name": "张三"}
SENT = '{"err_code":"Com:Success","data":{"message":{"id":123,"status":"queued"}}}'


def person(name="张三", qw_id="ZhangSan", work_code="YH001", state=1):
    return {"name": name, "qw_id": qw_id, "work_code": work_code, "state": state}


def sender(cfg, people, reply=SENT):
    """people：通讯录查到的人；给异常就抛。返回 (连接器, 假 http)。"""
    def staff(name):
        if isinstance(people, Exception):
            raise people
        return people

    http = FakeHttp(lambda m, u, b: reply)
    return Wecom(cfg, http=http, staff=staff), http


def test_send_translates_wecom_id_to_employee_no(cfg, con):
    add_msg(con, sender_no="ZhangSan")
    w, http = sender(cfg, [person(qw_id="Other", work_code="YH009"), person()])   # 同名的靠企微账号分清
    assert w.act("send_text", con, ITEM, "好的") == {"ok": True, "ext_id": "123", "status": "queued"}
    call = http.calls[0]
    assert call["url"] == "https://was.test/api/v1/open/messages/text"
    assert call["body"] == {"use_key_owner": True, "recipient_employee_no": "YH001", "recipient_type": "person", "text_content": "好的"}


def test_send_when_wecom_id_differs_only_in_case(cfg, con):
    add_msg(con, sender_no="zhangsan")
    w, http = sender(cfg, [person()])
    assert w.act("send_text", con, ITEM, "好")["ok"] is True
    assert http.calls[0]["body"]["recipient_employee_no"] == "YH001"


def test_send_without_wecom_id_needs_single_exact_name(cfg, con):
    w, http = sender(cfg, [person(), person(name="张三丰", work_code="YH002")])   # 通讯录是模糊匹配
    assert w.act("send_text", con, ITEM, "好")["ok"] is True
    assert http.calls[0]["body"]["recipient_employee_no"] == "YH001"


def test_send_refused_when_person_not_certain(cfg, con):
    w, http = sender(cfg, [person(), person(qw_id="Z2", work_code="YH002")])       # 没有企微账号又同名
    assert w.act("send_text", con, ITEM, "好") == {"ok": False, "error": "没找到张三的工号，没发出去，去企微里回"}
    add_msg(con, sender_no="ZhangSan")
    for people in ([], [person(qw_id="Other")], [person(state=-1)], [person(work_code="")], [person(qw_id=None)]):
        w, http = sender(cfg, people)
        assert w.act("send_text", con, ITEM, "好") == {"ok": False, "error": "没找到张三的工号，没发出去，去企微里回"}
        assert http.calls == []


def test_send_refused_when_staff_lookup_fails(cfg, con):
    add_msg(con, sender_no="ZhangSan")
    w, http = sender(cfg, RuntimeError("token expired"))
    assert w.act("send_text", con, ITEM, "好") == {"ok": False, "retry": True, "error": "通讯录查不了，没发出去，稍后再试"}
    assert http.calls == []


def test_send_rejection_shows_plain_words(cfg, con):
    add_msg(con, sender_no="ZhangSan")
    w, _ = sender(cfg, [person()], '{"err_code":"Com:BadRequest","data":{"reason":"recipient employee not found"}}')
    assert w.act("send_text", con, ITEM, "好") == {"ok": False, "error": "企微发送里没有张三这个人，没发出去，去企微里回"}
    w, _ = sender(cfg, [person()], '{"err_code":"Com:X","data":{"reason":"something raw"}}')
    assert w.act("send_text", con, ITEM, "好") == {"ok": False, "retry": True, "error": "发送没成功，企微发送服务没收下"}


def test_send_network_error_is_unknown(cfg, con):
    w, _ = sender(cfg, [person()])

    def boom(*a, **k):
        raise TimeoutError("timed out")
    w.http = boom
    r = w.act("send_text", con, ITEM, "好")
    assert r["ok"] is False and r["unknown"] is True


def test_build_registry(cfg):
    assert list(build(cfg)) == ["wecom"]


def test_send_without_recipient_refused(cfg, con):
    http = FakeHttp(lambda m, u, b: "{}")
    w = Wecom(cfg, http=http)
    r = w.act("send_text", con, {"conv": "g:R1", "to_name": None}, "好")
    assert r == {"ok": False, "error": "这个要去企微里回"}
    add_msg(con, conv="g:R1", channel="internal_group")
    row = con.execute("select conv, null as to_name from messages").fetchone()
    assert w.act("send_text", con, row, "好")["ok"] is False
    assert http.calls == []


def test_send_non_object_response_is_unknown(cfg, con):
    w, _ = sender(cfg, [person()], "[]")
    r = w.act("send_text", con, ITEM, "好")
    assert r == {"ok": False, "unknown": True, "error": "发送结果没确认，先别重发，去企微里看一眼"}


def test_replies_default_true():
    from core.connectors.base import Connector
    assert Connector.replies is True
    assert Wecom.replies is True


OK = '{"err_code":"Com:Success","data":{"message":{"id":9,"status":"queued"}}}'


def test_notify_self_uses_employee_no(cfg):
    cfg.extra["notify"] = {"wecom": True, "wecom_to_employee_no": "E007"}
    http = FakeHttp(lambda m, u, b: OK)
    assert Wecom(cfg, http=http).notify_self("日报好了") is True
    c = http.calls[0]
    assert (c["method"], c["url"]) == ("POST", "https://was.test/api/v1/open/messages/text")
    assert c["body"] == {"use_key_owner": True, "recipient_employee_no": "E007", "recipient_type": "person", "text_content": "日报好了"}


def test_notify_self_refuses_without_no_and_reports_failure(cfg):
    http = FakeHttp(lambda m, u, b: OK)
    assert Wecom(cfg, http=http).notify_self("x") is False and http.calls == []
    cfg.extra["notify"] = {"wecom_to_employee_no": "E007"}
    assert Wecom(cfg, http=FakeHttp(lambda m, u, b: '{"err_code":"Bad"}')).notify_self("x") is False


def test_pull_range_marks_processed_and_keeps_cursor(cfg, con):
    seen = []

    def routes(method, url, body):
        seen.append((body["id"], body["args"]["msg_time_begin"], body["args"]["msg_time_end"]))
        if body["id"] == 59:
            raise RuntimeError("HTTP Error 500")
        return archive_payload([REC])

    errs = Wecom(cfg, http=FakeHttp(routes)).pull_range(con, 1000, 2000, lambda *_: None)
    assert len(errs) == 1 and "#59" in errs[0]
    assert (61, 1000, 2000) in seen                      # 窗口不往回多看
    assert [r["processed"] for r in con.execute("select processed from messages")] == [1]
    assert store.meta_get(con, "wecom:cursor:61") is None


def test_pull_range_without_key(cfg, con, tmp_path):
    cfg.creds_files = [str(tmp_path / "none.env")]
    assert Wecom(cfg, http=FakeHttp(lambda *a: "")).pull_range(con, 1, 2, lambda *_: None) == ["缺少云坊 Key（BFF_KEY）"]


def test_mixed_message_keeps_text(cfg):
    """图文混排：内容在 mixed_contents 里，content 是空的。文字拼起来当文本存；去重键不变（按原始记录算）。"""
    w = Wecom(cfg)
    rec = {"from": "黄秋霞", "room_id": "R1", "msg_time": 5, "msg_type": "mixed", "content": "",
           "mixed_contents": [{"msg_type": "text", "content": "客户版本为啥不能勾选"},
                              {"msg_type": "image", "content": ""}, {"msg_type": "text", "content": "型号那列"}]}
    m = w.to_message(59, rec)
    assert m["msg_type"] == "text"
    assert m["content"] == "客户版本为啥不能勾选\n[图片]\n型号那列"
    plain = w.to_message(59, dict(rec, mixed_contents=None))
    assert m["key"] == plain["key"]          # 和以前存进库的那条是同一个键，不会重复入库
    assert w.to_message(59, dict(rec, mixed_contents="坏的"))["msg_type"] == "mixed"


IMG = "https://www.example.com/static-cf/qywechat/conversation_chat/a/b.png"


def test_image_message_url_from_file_url_or_content(cfg):
    """纯图片（数字人版 11-16 查实的格式）：地址在 file_url 或 content 里。"""
    w = Wecom(cfg)
    a = w.to_messages(61, {"from": "许川", "to": "爱丽丝", "msg_time": 7, "msg_type": "image", "content": "", "file_url": IMG})
    b = w.to_messages(61, {"from": "许川", "to": "爱丽丝", "msg_time": 8, "msg_type": "image", "content": IMG})
    assert [(m["msg_type"], m["content"]) for m in a + b] == [("image", IMG), ("image", IMG)]
    c = w.to_messages(61, {"from": "许川", "to": "爱丽丝", "msg_time": 9, "msg_type": "image", "content": "[链接已过滤]"})
    assert (c[0]["msg_type"], c[0]["content"]) == ("image", "[链接已过滤]")   # 没有地址：照原样存，页面显示 [图片]


def test_mixed_message_splits_images(cfg):
    """图文混排：文字一条（原来的去重键），每张图另存一条图片消息（键带 #img 序号）。"""
    w = Wecom(cfg)
    rec = {"from": "黄崇山", "to": "爱丽丝", "msg_time": 10, "msg_type": "mixed", "content": "",
           "mixed_contents": [{"msg_type": "image", "file_url": IMG, "content": ""}, {"msg_type": "text", "content": "看下这个"}]}
    ms = w.to_messages(61, rec)
    assert [(m["msg_type"], m["content"]) for m in ms] == [("text", "[图片]\n看下这个"), ("image", IMG)]
    assert ms[0]["key"] == w.to_message(61, rec)["key"] and ms[1]["key"] == ms[0]["key"] + "#img0"
    assert ms[1]["msg_time"] == 10 and ms[1]["conv"] == ms[0]["conv"] and ms[1]["at_me"] == 0


def test_pull_stores_split_images(cfg, con):
    rec = {"from": "黄崇山", "to": "爱丽丝", "msg_time": 99990, "msg_type": "mixed", "content": "",
           "mixed_contents": [{"msg_type": "text", "content": "看图"}, {"msg_type": "image", "content": IMG}]}
    http = FakeHttp(lambda m, u, b: archive_payload([rec] if b["id"] == 61 else []))
    Wecom(cfg, http=http).pull(con, now=100000, log=lambda *_: None)
    got = con.execute("select msg_type, content from messages order by key").fetchall()
    assert [tuple(r) for r in got] == [("text", "看图\n[图片]"), ("image", IMG)]


def _room(rid, name, t=1):
    return {"room_id": rid, "room_name": name, "msg_time": t}


def test_group_send_by_room_name(cfg, con, monkeypatch):
    monkeypatch.setattr("core.config.creds", lambda c: {"WAS_API_KEY": "k"})
    sent = []

    def http(method, url, headers, body=None, timeout=0):
        sent.append(body)
        return json.dumps({"err_code": "Com:Success", "data": {"message": {"id": 9, "status": "pending"}}})
    w = Wecom(cfg, http=http)
    con.execute("insert into items(id,kind,source,conv,channel,title,to_name,status) "
                "values('g1','reply','wecom','g:R1','internal_group','群（甲等）','','open')")
    w.remember_rooms(con, [_room("R1", "新名", 2), _room("R1", "旧名", 1)])
    it = con.execute("select * from items where id='g1'").fetchone()
    assert (it["title"], it["to_name"]) == ("新名", "新名")   # 已有的回复也补上
    assert w.label("g:R1", "internal_group", [])[0] == "新名"
    assert w.reply_to("g:R1", "internal_group", "新名") == "新名"
    assert w.risk("send_text", it) == 2                        # 群仍然不自动发
    assert w.act("send_text", con, it, "好")["ext_id"] == "9"
    assert sent == [{"use_key_owner": True, "recipient_name": "新名", "recipient_type": "group", "text_content": "好"}]


def test_group_same_name_refused(cfg, con, monkeypatch):
    monkeypatch.setattr("core.config.creds", lambda c: {"WAS_API_KEY": "k"})
    w = Wecom(cfg, http=lambda *a: 1 / 0)
    w.remember_rooms(con, [_room("R1", "群"), _room("R2", "群"), _room("R3", "")])
    assert [w.reply_to(f"g:{r}", "internal_group", "x") for r in ("R1", "R2", "R3")] == ["", "", ""]
    r = w.act("send_text", con, {"conv": "g:R1", "to_name": "群"}, "好")
    assert not r["ok"] and not r.get("unknown")


def test_own_group_message_by_account_or_name(cfg):
    w = Wecom(cfg)
    w.me_ids = {"0001"}
    base = {"room_id": "R1", "msg_time": 1, "msg_type": "text", "content": "好"}
    for x in ({"from": "0001"}, {"from": "acc", "from_name": cfg.me}):
        m = w.to_message(59, {**base, **x})
        assert (m["inbound"], m["sender"]) == (0, cfg.me)
    m = w.to_message(59, {**base, "from": "acc", "from_name": "别人"})
    assert (m["inbound"], m["sender"]) == (1, "acc")


def test_send_to_named_colleague_from_any_source(cfg, con):
    people = [person(name="郑伟", work_code="YH9")]
    w, http = sender(cfg, people)
    it = {"source": "mail", "conv": "m:1", "channel": "mail"}
    assert w.send_to(con, it, "郑伟", "好了")["ok"] and http.calls[0]["body"]["recipient_employee_no"] == "YH9"
    people.append(person(name="郑伟", work_code="YH8"))   # 同名认不准就不发
    assert not w.send_to(con, it, "郑伟", "好了")["ok"] and len(http.calls) == 1


def test_name_with_number_or_english_suffix(cfg):
    gone = person(name="郑伟", work_code="OLD", state=-1)
    w, _ = sender(cfg, [gone, person(name="郑伟02369", work_code="YH9"), person(name="郑伟琪", work_code="YH7")])
    assert w.employee_no("郑伟", "") == "YH9"
    assert sender(cfg, [person(name="郭晋(Doris)", work_code="YH6")])[0].employee_no("郭晋", "") == "YH6"
    assert sender(cfg, [person(name="郑伟01", work_code="A"), person(name="郑伟02", work_code="B")])[0].employee_no("郑伟", "") == ""


# ---------- 附件 ----------
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def uploader(replies):
    calls = []

    def up(url, headers, fields, filename, data, timeout=120):
        calls.append({"url": url, "fields": fields, "filename": filename, "data": data})
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    return up, calls


def test_send_text_then_image_then_file(cfg, con, tmp_path):
    add_msg(con, sender_no="ZhangSan")
    (tmp_path / "图.png").write_bytes(PNG)
    (tmp_path / "报价.xlsx").write_bytes(b"PK\x03\x04xx")
    up, calls = uploader(['{"err_code":"Com:Success","data":{"message":{"id":124,"status":"queued"}}}',
                          '{"err_code":"Com:Success","data":{"message":{"id":125,"status":"sent"}}}'])
    w, http = sender(cfg, [person()])
    w.upload, w.sleep, tracked = up, lambda s: None, []
    w.track = lambda i: tracked.append(i) or ("queued" if len(tracked) == 1 else "success")   # 第一段等一轮才办完
    r = w.act("send_text", con, ITEM, "看图", files=[tmp_path / "图.png", tmp_path / "报价.xlsx"])
    assert r["ok"] and r["ext_id"] == "125" and [x["ext_id"] for x in r["parts"]] == ["123", "124", "125"]
    assert tracked == ["123", "123", "124"]   # 上一段办完才发下一段
    assert http.calls[0]["body"]["text_content"] == "看图"
    assert calls[0]["url"] == "https://was.test/api/v1/open/messages/image/upload"
    assert calls[1]["url"] == "https://was.test/api/v1/open/messages/file/upload"
    assert calls[0]["fields"] == {"use_key_owner": "true", "recipient_employee_no": "YH001", "recipient_type": "person"}
    assert (calls[0]["filename"], calls[0]["data"]) == ("图.png", PNG)


def test_only_file_skips_text(cfg, con, tmp_path):
    add_msg(con, sender_no="ZhangSan")
    (tmp_path / "a.png").write_bytes(PNG)
    up, calls = uploader([SENT])
    w, http = sender(cfg, [person()])
    w.upload = up
    assert w.send_to(con, {"source": "wecom", "channel": "internal_direct", "conv": ITEM["conv"]}, "张三", "",
                     files=[tmp_path / "a.png"]) == {"ok": True, "ext_id": "123", "status": "queued"}
    assert http.calls == [] and len(calls) == 1


def test_file_failure_after_text_does_not_ask_retry(cfg, con, tmp_path):
    add_msg(con, sender_no="ZhangSan")
    (tmp_path / "a.png").write_bytes(PNG)
    up, _ = uploader(['{"err_code":"Bad"}'])
    w, _ = sender(cfg, [person()])
    w.upload, w.track = up, lambda i: "sent"
    r = w.act("send_text", con, ITEM, "看图", files=[tmp_path / "a.png"])
    assert not r["ok"] and not r.get("retry") and r["error"].startswith("文字已经发出去了") and "a.png" in r["error"]


def test_missing_file_not_sent(cfg, con, tmp_path):
    add_msg(con, sender_no="ZhangSan")
    w, http = sender(cfg, [person()])
    w.upload, _ = uploader([])
    r = w.act("send_text", con, ITEM, "", files=[tmp_path / "没有.png"])
    assert r == {"ok": False, "error": "「没有.png」读不到了，没发出去"} and http.calls == []


def test_is_image_and_safe_name():
    from core.connectors.wecom import is_image, safe_name
    assert is_image(PNG) and is_image(b"\xff\xd8\xff\xe0") and is_image(b"RIFF\0\0\0\0WEBPVP8")
    assert not is_image(b"GIF89a") and not is_image(b"%PDF")
    assert safe_name("a\nb.png") == "a_b.png" and len(safe_name("长" * 200 + ".png").encode()) <= 241
    assert safe_name("长" * 200 + ".png").endswith(".png")


def test_first_part_failed_stops_and_can_retry(cfg, con, tmp_path):
    add_msg(con, sender_no="ZhangSan")
    (tmp_path / "a.png").write_bytes(PNG)
    up, calls = uploader([])
    w, _ = sender(cfg, [person()])
    w.upload, w.track = up, lambda i: "failed"
    r = w.act("send_text", con, ITEM, "看图", files=[tmp_path / "a.png"])
    assert r["ok"] is False and r["retry"] and calls == []
    w.track = lambda i: None   # 一直查不到：结果不明，不重发
    w.sleep = lambda s: None
    r = w.act("send_text", con, ITEM, "看图", files=[tmp_path / "a.png"])
    assert r["unknown"] and calls == []
