import imaplib
import smtplib
import threading
import time
from email.message import EmailMessage
from email.utils import parseaddr

import pytest

from core import actions, connectors, mail_settings, pipeline, sort, store, talk, web
from core.connectors.base import RISK_EXTERNAL
from core.connectors.mail import Mail, body_text, html_text, is_robot, key_of, own_words
from tests.test_web import call

NOW = 1_900_000_000
ME = "alice@corp.test"


def eml(frm="张三 <zhang@corp.test>", to=f"爱丽丝 <{ME}>", subject="报价确认", body="请确认报价", mid="<a1@x>", cc="", **h):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = frm, to, subject, mid
    if cc:
        m["Cc"] = cc
    for k, v in h.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return m


class FakeBox:
    """folders: {名字: [(uid, 时间, 邮件)]}"""
    def __init__(self, folders, bad_login=False):
        self.folders, self.bad_login, self.cmds = folders, bad_login, []

    def login(self, u, p):
        if self.bad_login:
            raise imaplib.IMAP4.error("LOGIN failed")

    def xatom(self, *a):
        self.cmds.append(a)

    def list(self):
        return "OK", [b'() "/" "INBOX"', b'(\\Sent) "/" "&XfJT0ZAB-"']

    def select(self, name, readonly=False):
        assert readonly
        self.cur = self.folders.get(name.strip('"'), [])
        return "OK", [b"1"]

    def response(self, name):
        return name, [b"7"]

    def uid(self, cmd, *a):
        self.cmds.append((cmd, *a))
        if cmd == "SEARCH":
            if a[1].startswith("SINCE"):
                us = [u for u, _, _ in self.cur]
            else:
                lo = int(a[1][4:].split(":")[0])
                us = [u for u, _, _ in self.cur if u >= lo] or [u for u, _, _ in self.cur][-1:]
            return "OK", [" ".join(map(str, us)).encode()]
        assert "BODY.PEEK" in a[1]
        u, t, m = next(x for x in self.cur if x[0] == int(a[0]))
        raw = m if isinstance(m, bytes) else m.as_bytes()
        return "OK", [(f'1 (UID {u} INTERNALDATE {imaplib.Time2Internaldate(t)} BODY[]<0> {{{len(raw)}}}'.encode(), raw), b")"]

    def logout(self):
        pass


class FakeSmtp:
    def __init__(self, fail=None, bad_login=False):
        self.fail, self.bad_login, self.sent = fail, bad_login, []

    def login(self, u, p):
        if self.bad_login:
            raise smtplib.SMTPAuthenticationError(535, b"no")

    def send_message(self, m, from_addr, to_addrs):
        if self.fail:
            raise self.fail
        self.sent.append((m, from_addr, to_addrs))

    def quit(self):
        raise smtplib.SMTPServerDisconnected("x")


@pytest.fixture
def mcfg(cfg, tmp_path):
    cfg.sources = ["mail"]
    cfg.extra["mail"] = {"address": ME, "skip_from": ["gitlab"],
                         "settings_file": str(tmp_path / "ms" / "m.json")}
    assert mail_settings.save(cfg, {"password": "code"})["ok"]
    return cfg


def conn_with(cfg, inbox=(), sent=(), smtp=None, **kw):
    box = FakeBox({"INBOX": list(inbox), "&XfJT0ZAB-": list(sent)}, **kw)
    c = Mail(cfg, imap=lambda host: box, smtp=lambda host: smtp)
    c.box = box
    return c


def rows(con):
    return con.execute("select * from messages order by msg_time").fetchall()


def test_pull_threads_both_folders(mcfg, con):
    c = conn_with(mcfg, [(1, NOW - 300, eml()), (2, NOW - 100, eml(mid="<a3@x>", In_Reply_To="<a2@x>", References="<a1@x> <a2@x>"))],
                  [(9, NOW - 200, eml(frm=f"爱丽丝 <{ME}>", to="张三 <zhang@corp.test>", mid="<a2@x>", In_Reply_To="<a1@x>"))])
    assert c.pull(con, NOW, lambda *_: None) == []
    r = rows(con)
    assert len({x["conv"] for x in r}) == 1 and [x["inbound"] for x in r] == [1, 0, 1]
    assert r[0]["sender"] == "张三" and r[0]["sender_no"] == "zhang@corp.test" and r[0]["at_me"] == 1
    assert r[1]["sender"] == "爱丽丝" and r[1]["receiver"] == "张三"
    assert r[0]["content"] == "主题：报价确认\n收件人：爱丽丝\n\n请确认报价"
    assert c.box.cmds[0][0] == "ID"
    c.box.cmds.clear()
    assert c.pull(con, NOW + 120, lambda *_: None) == []   # 没新邮件：不重取
    assert not [x for x in c.box.cmds if x[0] == "FETCH"] and len(rows(con)) == 3


def test_pull_window_and_filters(mcfg, con):
    c = conn_with(mcfg, [
        (1, NOW - 4 * 86400, eml(mid="<old@x>")), (2, NOW, eml(mid="<n@x>", List_Unsubscribe="<http://u>")),
        (3, NOW, eml(mid="<g@x>", frm="gitlab@corp.test")), (4, NOW, eml(mid="<s@x>", frm=f"我 <{ME}>")),
        (5, NOW, eml(mid="<ok@x>", to="项目组 <team@corp.test>", List_Id="<team>")), (6, NOW, b"\xff\xfe bad")])
    assert c.pull(con, NOW, lambda *_: None) == []
    assert [x["key"] for x in rows(con)] == [key_of("<ok@x>")]
    assert rows(con)[0]["at_me"] == 0


@pytest.mark.parametrize("kw,robot", [
    ({}, False), ({"frm": "no-reply@x.test"}, True), ({"frm": "noreplyman@x.test"}, False), ({"Auto_Submitted": "auto-generated"}, True),
    ({"Auto_Submitted": "no"}, False), ({"Precedence": "bulk"}, True), ({"Precedence": "list"}, False), ({"frm": "MAILER-DAEMON@x.test"}, True)])
def test_is_robot(kw, robot):
    assert is_robot(eml(**kw)) is robot


def test_body_and_quotes():
    m = EmailMessage()
    m.set_content("<style>x{}</style><p>你好</p><p>看 <a href='https://a.test/1'>这里</a></p>", subtype="html")
    m.add_attachment(b"1", maintype="application", subtype="pdf", filename="合同.pdf")
    assert body_text(m) == "你好\n\n看 这里 ( https://a.test/1 )"
    assert html_text("a<br>b") == "a\nb"
    assert own_words("好的\n\n---- 回复的原邮件 ----\n旧") == "好的"
    assert own_words("好的\n在 2026-12-01，张三 写道：\n> 旧") == "好的"
    assert own_words("好的\n发件人：张三\n发送时间：昨天\n旧") == "好的"
    assert own_words("发件人：请填财务\n其他照旧") == "发件人：请填财务\n其他照旧"
    assert own_words("看下\n---- 原始邮件 ----\n旧", "转发：x") == "看下\n---- 原始邮件 ----\n旧"


def test_attachment_names_only(mcfg, con):
    m = eml()
    m.add_attachment(b"secret", maintype="application", subtype="pdf", filename="合同.pdf")
    conn_with(mcfg, [(1, NOW, m)]).pull(con, NOW, lambda *_: None)
    assert rows(con)[0]["content"].endswith("请确认报价\n[附件 合同.pdf]")


def test_fake_display_name_uses_address(mcfg, con):
    conn_with(mcfg, [(1, NOW, eml(frm="爱丽丝 <evil@x.test>"))]).pull(con, NOW, lambda *_: None)
    r = rows(con)[0]
    assert r["sender"] == "evil@x.test" and r["inbound"] == 1


def test_auth_backoff_until_creds_change(mcfg, con):
    c = conn_with(mcfg, bad_login=True)
    tries = []
    c.imap = lambda host: tries.append(1) or c.box
    for t in (NOW, NOW + 120):
        assert c.explain(c.pull(con, t, lambda *_: None)) == "邮箱登录被拒，去「设置」里检查授权码"
    assert len(tries) == 1
    import os
    os.utime(mail_settings.path(mcfg), ns=(1, time.time_ns() + 10**10))
    c.pull(con, NOW + 240, lambda *_: None)
    assert len(tries) == 2


def test_missing_creds_and_offline(cfg, mcfg, con):
    def down(host):
        raise OSError("x")
    c = conn_with(mcfg)
    c.imap = down
    assert c.explain(c.pull(con, NOW, lambda *_: None)) == "连不上邮箱，下一轮再试"
    mail_settings.path(mcfg).unlink()
    assert c.explain(c.pull(con, NOW, lambda *_: None)) == "邮箱还没配好，去「设置」里填"


def sorted_by_run(mcfg, con, c, now, reply="确认，没问题", todo="核对报价"):
    """拉完一轮后，照分拣 run 的决定写库：回一句（成草稿）、建一件事。"""
    conv = rows(con)[0]["conv"]
    key = con.execute("select key from messages where conv=? and inbound=1 order by msg_time desc", (conv,)).fetchone()[0]
    s = sort.Sorter(mcfg, {"mail": c}, log=lambda *a: None, notify_fn=lambda *a, **k: True)
    x = s.context(con, sort.part_of(conv), [{"msg": key}], now)
    hs = sort.handlers(s, x, lambda: store.connect(mcfg.db_path), None, None)
    if reply:
        hs["reply"][0]({"text": reply})
    if todo:
        hs["new_task"][0]({"title": todo, "action": "核对", "msgs": [1]})
    return s, x


def make_item(mcfg, con, smtp):
    mcfg.allow_auto = True
    now = int(time.time())
    c = conn_with(mcfg, [(1, now - 60, eml())], smtp=smtp)
    pipeline.run_pull(mcfg, {"mail": c}, {}, None, lambda *_: None, now=now)
    sorted_by_run(mcfg, con, c, now)
    return c, con.execute("select * from items where kind='reply'").fetchone()


def test_triage_and_send(mcfg, con):
    smtp = FakeSmtp()
    c, it = make_item(mcfg, con, smtp)
    assert smtp.sent == []
    assert it["title"] == "张三：报价确认" and it["place"] == "邮件 · zhang@corp.test" and it["to_name"]
    todo = next(i for i in web.items_json(con, mcfg) if i["kind"] == "todo")
    assert todo["person"] == "张三：报价确认" and todo["where"].endswith("· 邮件")
    r = actions.send(con, mcfg, {"mail": c}, {}, it["id"], track=False)
    assert r["ok"]
    m, frm, to = smtp.sent[0]
    assert (frm, to) == (ME, ["zhang@corp.test"]) and m["Subject"] == "Re: 报价确认"
    assert m["In-Reply-To"] == "<a1@x>" and m["References"] == "<a1@x>"
    assert parseaddr(m["To"])[1] == "zhang@corp.test" and m["Cc"] is None and m.get_content().strip() == "确认，没问题"
    assert store.get_item(con, it["id"])["status"] == "sent"
    # 自己发的已经记上；从已发送里再拉到同一封不重复
    mine = con.execute("select * from messages where inbound=0").fetchall()
    assert len(mine) == 1 and mine[0]["conv"] == it["conv"] and mine[0]["key"] == key_of(r["message_id"])
    c.box.folders["&XfJT0ZAB-"] = [(5, int(time.time()), m)]
    c.pull(con, int(time.time()), lambda *_: None)
    assert len(rows(con)) == 2


@pytest.mark.parametrize("smtp,status", [
    (FakeSmtp(bad_login=True), "open"), (FakeSmtp(fail=smtplib.SMTPDataError(550, b"x")), "open"),
    (FakeSmtp(fail=smtplib.SMTPRecipientsRefused({})), "open"), (FakeSmtp(fail=smtplib.SMTPServerDisconnected("x")), "unknown"),
    (FakeSmtp(fail=TimeoutError()), "unknown")])
def test_send_failures(mcfg, con, smtp, status):
    c, it = make_item(mcfg, con, smtp)
    assert not actions.send(con, mcfg, {"mail": c}, {}, it["id"], track=False)["ok"]
    it = store.get_item(con, it["id"])
    assert it["status"] == status
    if status == "unknown":
        assert "邮箱" in it["ask"]


def test_only_sends_to_shown_address(mcfg, con):
    smtp = FakeSmtp()
    c, it = make_item(mcfg, con, smtp)
    store.update_item(con, it["id"], place="邮件 · other@x.test")
    con.commit()
    assert not actions.send(con, mcfg, {"mail": c}, {}, it["id"], track=False)["ok"] and smtp.sent == []


def test_talk_sends_mail_in_thread(mcfg, con):
    smtp = FakeSmtp()
    c, it = make_item(mcfg, con, smtp)
    assert "写明收件人" in talk.say(con, mcfg, {"mail": c}, it["id"], "hi")["error"] and smtp.sent == []
    r = talk.say(con, mcfg, {"mail": c}, it["id"], "已经有权限了", "zhang@corp.test", mail={"reply_to": code("<a1@x>")})
    assert r == {"ok": True, "to": "zhang@corp.test", "by": "邮箱", "text": "已经有权限了"}
    m, _, to = smtp.sent[0]
    assert to == ["zhang@corp.test"] and m["In-Reply-To"] == "<a1@x>" and m["Subject"] == "Re: 报价确认"
    assert parseaddr(m["To"]) == ("张三", "zhang@corp.test")
    assert talk.say(con, mcfg, {"mail": c}, it["id"], "hi", "li@corp.test")["ok"] and smtp.sent[1][2] == ["li@corp.test"]
    for bad in ("a@evil.cn,b@corp.test", "a@corp.test\nBcc: x@y.cn", "<a@corp.test>"):
        assert not talk.say(con, mcfg, {"mail": c}, it["id"], "hi", bad)["ok"]
    assert len(smtp.sent) == 2 and c.risk("send_text", it) == RISK_EXTERNAL   # 自动流程仍不发邮件


def test_registered():
    assert connectors.REGISTRY["mail"] is Mail and connectors.app_of("mail") == "邮箱" and connectors.app_of("memory") == "企微"


def test_settings_save_rules(mcfg):
    p = mail_settings.path(mcfg)
    assert p.stat().st_mode & 0o777 == 0o600 and p.parent.stat().st_mode & 0o777 == 0o700
    j = mail_settings.to_json(mcfg)
    assert j["has_password"] and "password" not in j and j["address"] == ME
    for body, field in [({"address": "x"}, "address"), ({"imap_host": "a/b"}, "imap_host"), ({"password": "a b"}, "password"),
                        ({"enabled": 1}, "enabled"), ({"skip_from": "x"}, "skip_from"), ({"address": 3}, "address"),
                        ({"smtp_host": "evil.test"}, "password"), ({"address": "b@x.test"}, "password")]:
        r = mail_settings.save(mcfg, body)
        assert not r["ok"] and r["field"] == field
    assert mail_settings.save(mcfg, {"password": "", "skip_from": [" a ", ""], "imap_host": "IMAP.qiye.163.com"})["ok"]
    s = mail_settings.load(mcfg)
    assert s["password"] == "code" and s["skip_from"] == ["a"]
    assert mail_settings.save(mcfg, {"smtp_host": "s.test", "password": "new"})["ok"]
    mcfg.extra["mail"]["imap_host"] = "moved.test"   # 改 config.toml 不会把授权码带去别的服务器
    assert mail_settings.load(mcfg)["imap_host"] == "imap.qiye.163.com"


def test_disabled_does_nothing(mcfg, con):
    smtp = FakeSmtp()
    c, it = make_item(mcfg, con, smtp)
    mail_settings.save(mcfg, {"enabled": False})
    c.imap = None
    assert c.pull(con, NOW, lambda *_: None) == []
    assert not actions.send(con, mcfg, {"mail": c}, {}, it["id"], track=False)["ok"] and smtp.sent == []


def test_check(mcfg):
    assert conn_with(mcfg, smtp=FakeSmtp()).check() == {"ok": True}
    assert conn_with(mcfg, smtp=FakeSmtp(), bad_login=True).check()["field"] == "password"
    assert conn_with(mcfg, smtp=FakeSmtp(bad_login=True)).check()["field"] == "smtp_host"


def test_settings_api(mcfg, con):
    app = web.App(mcfg, {"mail": conn_with(mcfg, smtp=FakeSmtp())}, None)
    srv = web.make_server(app, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert call(base, "/api/settings/mail")[1]["has_password"] is True
        assert call(base, "/api/settings/mail", {"password": "n2"}) == (200, {"ok": True})
        assert call(base, "/api/settings/mail", {"address": "bad"})[0] == 400
        assert call(base, "/api/settings/mail", {"password": "x"}, origin="http://evil.test")[0] == 403
        assert call(base, "/api/settings/mail/test", {}) == (200, {"ok": True})
        assert call(base, "/api/state")[1]["mail"] is True
        app.conns = {}
        assert call(base, "/api/settings/mail")[0] == 404
    finally:
        srv.shutdown()
    assert mail_settings.load(mcfg)["password"] == "n2"


def test_reply_without_headers_joins_thread_by_subject(mcfg, con):
    """有的客户端（如网易企业邮）回信不带 In-Reply-To / References：按「回复：同一主题」且往来的人对得上接回原来那串。"""
    orig = eml(to=f"王总 <w@corp.test>, 爱丽丝 <{ME}>", subject="权限申请")
    ok = eml(frm="王总 <w@corp.test>", to=f"爱丽丝 <{ME}>, 张三 <zhang@corp.test>", subject="回复：权限申请", mid="<b1@x>", body="同意")
    stranger = eml(frm="路人 <x@other.test>", subject="Re: 权限申请", mid="<b2@x>")    # 人对不上
    plain = eml(frm="王总 <w@corp.test>", subject="权限申请", mid="<b3@x>")            # 没有回复前缀
    c = conn_with(mcfg, [(1, NOW - 300, orig), (2, NOW - 200, ok), (3, NOW - 100, stranger), (4, NOW - 50, plain)])
    c.pull(con, NOW, lambda *_: None)
    conv = {r["key"]: r["conv"] for r in rows(con)}
    a, b, x, y = (conv[key_of(m)] for m in ("<a1@x>", "<b1@x>", "<b2@x>", "<b3@x>"))
    assert a == b and len({a, x, y}) == 3


def test_quoted_history_given_when_thread_missing(mcfg, con):
    """回信里引用的往来：原信不在库里时一起给模型看；原信在同一串里时不重复给。页面上的正文只留这封自己写的。"""
    now = int(time.time())
    quoted = "同意\n\n李乐乐<l@corp.test> 在 12/10/2026, 19:14写道：\n\n方经理：请在任总审批后开通到货异常管理权限"
    c = conn_with(mcfg, [(1, now - 60, eml(frm="任小娇 <r@corp.test>", subject="回复：权限申请", body=quoted))])
    pipeline.run_pull(mcfg, {"mail": c}, {}, None, lambda *_: None, now=now)
    s_, x = sorted_by_run(mcfg, con, c, now, reply="", todo="")
    p = sort.build_prompt(con, mcfg, x, mcfg.data_dir / "w")
    assert "开通到货异常管理权限" in p
    row = rows(con)[0]
    assert row["content"].endswith("同意") and "到货异常" in row["quoted"]

def thread_item(mcfg, con, smtp):
    """张三发来（抄送李四、外面的王五），李四接着回了一封（抄送张三）：一串两封。"""
    mcfg.allow_auto = True
    now = int(time.time())
    first = eml(cc="李四 <li@corp.test>, 王五 <wang@out.test>", body="请确认报价")
    second = eml(frm="李四 <li@corp.test>", cc="张三 <zhang@corp.test>", subject="回复：报价确认", mid="<a2@x>",
                 body="我这边没问题", In_Reply_To="<a1@x>", References="<a1@x>")
    c = conn_with(mcfg, [(1, now - 120, first), (2, now - 60, second)], smtp=smtp)
    pipeline.run_pull(mcfg, {"mail": c}, {}, None, lambda *_: None, now=now)
    sorted_by_run(mcfg, con, c, now)
    return c, con.execute("select * from items where kind='reply'").fetchone()


def code(mid):
    return "信" + key_of(mid)[:6]


def test_talk_materials_show_letters_and_addresses(mcfg, con, tmp_path):
    """办理资料里每封信有编号，收件人、抄送带地址：回哪封、抄送谁由模型自己定。"""
    c, it = thread_item(mcfg, con, FakeSmtp())
    p = talk.build_prompt(con, mcfg, it, tmp_path / "w")
    assert code("<a1@x>") in p and code("<a2@x>") in p
    assert "li@corp.test" in p and "wang@out.test" in p and "zhang@corp.test" in p


def test_talk_reply_all_with_quote(mcfg, con):
    smtp = FakeSmtp()
    c, it = thread_item(mcfg, con, smtp)
    r = talk.say(con, mcfg, {"mail": c}, it["id"], "好的，按这个价走", "li@corp.test",
                 mail={"reply_to": code("<a2@x>"), "cc": ["zhang@corp.test", ME, "li@corp.test"], "quote": True})
    assert r["ok"] and r["cc"] == ["zhang@corp.test"]
    m, _, to = smtp.sent[0]
    assert to == ["li@corp.test", "zhang@corp.test"] and parseaddr(m["Cc"])[1] == "zhang@corp.test"
    assert m["Subject"] == "Re: 报价确认" and m["In-Reply-To"] == "<a2@x>" and m["References"] == "<a1@x> <a2@x>"
    body = m.get_content()
    assert body.startswith("好的，按这个价走") and "原始邮件" in body and "我这边没问题" in body and "li@corp.test" in body
    # 拉回已发送时，正文只留自己写的，引用的原信不重复进会话
    mine = con.execute("select * from messages where inbound=0").fetchone()
    assert mine["conv"] == it["conv"] and "我这边没问题" not in mine["content"] and "我这边没问题" in mine["quoted"]


def test_reply_to_letter_routed_from_other_conv(mcfg, con):
    """事情来自企微私聊，邮件是分拣/等回复转过来的：回信时按编号也要找得到（12-17 实测：领导回「同意」的那封）。"""
    from core import inbox
    smtp = FakeSmtp()
    c, it = thread_item(mcfg, con, smtp)
    mail_conv = it["conv"]
    con.execute("update items set conv='p:internal_direct:张三' where id=?", (it["id"],))
    it = store.get_item(con, it["id"])
    say = lambda: talk.say(con, mcfg, {"mail": c}, it["id"], "已开通", "li@corp.test", mail={"reply_to": code("<a2@x>")})  # noqa: E731
    assert "找不到" in say()["error"]
    a2 = key_of("<a2@x>")
    inbox.put(con, f"reply:{a2}:{it['id']}", inbox.part_of(it["id"]), "reply", msg=a2, person="李四", via="sort")
    assert store.convs_of(con, it["id"]) == ["p:internal_direct:张三", mail_conv]
    assert say()["ok"] and smtp.sent[-1][0]["In-Reply-To"] == "<a2@x>"
    assert talk.say(con, mcfg, {"mail": c}, it["id"], "x", "li@corp.test", mail={"reply_to": a2})["ok"]   # 整串编号也认
    con.execute("insert into meta(k,v) values(?,?)", (f"not-mine:{a2}:{it['id']}", "1"))   # 退回去的不算
    assert "找不到" in say()["error"]


def test_talk_mail_choices(mcfg, con):
    smtp = FakeSmtp()
    c, it = thread_item(mcfg, con, smtp)
    say = lambda to="zhang@corp.test", **kw: talk.say(con, mcfg, {"mail": c}, it["id"], "收到", to, mail=kw)  # noqa: E731
    assert say(reply_to=code("<a1@x>"), quote=False)["ok"]
    m = smtp.sent[-1][0]
    assert m["In-Reply-To"] == "<a1@x>" and m.get_content().strip() == "收到" and m["Cc"] is None
    assert say(subject="下周的报价")["ok"]   # 不写回哪封 = 新起一封
    m = smtp.sent[-1][0]
    assert m["Subject"] == "下周的报价" and m["In-Reply-To"] is None and m.get_content().strip() == "收到"
    n = len(smtp.sent)
    assert "找不到" in say(reply_to="信000000")["error"]
    assert not say(reply_to=code("<a1@x>"), cc=["bad"])["ok"]
    assert not say(reply_to=code("<a1@x>"), cc=["a@corp.test\nBcc: x@y.cn"])["ok"]
    assert "邮件" in say(to="郑伟", cc=["li@corp.test"])["error"]
    assert len(smtp.sent) == n


def test_write_with_attachment(mcfg, con, tmp_path):
    smtp = FakeSmtp()
    c, it = make_item(mcfg, con, smtp)
    (tmp_path / "报价.pdf").write_bytes(b"%PDF-1.4 x")
    r = c.write(con, it, "zhang@corp.test", "附件是报价", files=[tmp_path / "报价.pdf"])
    assert r["ok"]
    m = smtp.sent[0][0]
    att = list(m.iter_attachments())
    assert [(a.get_filename(), a.get_content_type(), a.get_content()) for a in att] == [("报价.pdf", "application/pdf", b"%PDF-1.4 x")]
