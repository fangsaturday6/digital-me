"""企业邮箱与 Outlook 共存，不跨账号接串、发信或重试。"""
import email
import email.policy
from email.utils import parseaddr
from types import SimpleNamespace

import pytest

import core
from core import mail_settings, store
from core.connectors import mail
from tests import test_mail
from tests.test_mail import ME, NOW, FakeSmtp, conn_with, eml, rows

PERSONAL = "alice@outlook.test"
OTHER = "other@outlook.test"
TO = "zhang@corp.test"
mcfg = test_mail.mcfg


class GraphError(Exception):
    def __init__(self, message, unknown=False):
        super().__init__(message)
        self.unknown = unknown


@pytest.fixture
def dual(mcfg, monkeypatch):
    sent = []
    smtp = FakeSmtp()
    auth = SimpleNamespace(OutlookError=GraphError,
                           status=lambda cfg: {"enabled": True, "connected": True, "address": PERSONAL},
                           send=lambda cfg, address, raw: sent.append((address, raw)))
    monkeypatch.setattr(core, "outlook_auth", auth, raising=False)
    monkeypatch.setattr(core, "outlook_sync", SimpleNamespace(pull=lambda *a: []), raising=False)
    return conn_with(mcfg, [(1, NOW, eml())], smtp=smtp), auth, sent, smtp


def add(c, con, address, at=NOW, **kwargs):
    data = c.to_message(con, eml(to=address, **kwargs), at, False, address, outlook=address != ME)
    assert store.insert_message(con, data) == 1
    return data


def item(c, con, row):
    title, place = c.label(row["conv"], "mail", [row])
    con.execute("insert into items(id,conv,title,place,last_msg_time,source) values('a',?,?,?,?,'mail')",
                (row["conv"], title, place, row["msg_time"]))
    return store.get_item(con, "a")


def test_keys_references_and_subject_are_partitioned(dual, con):
    c, *_ = dual
    corp = add(c, con, ME)
    assert corp["key"] == mail.key_of("<a1@x>") and corp["conv"].startswith("m:")
    personal = add(c, con, PERSONAL)
    other = add(c, con, OTHER)
    assert len({r["conv"] for r in rows(con)}) == 3
    for addr, first in ((ME, corp), (PERSONAL, personal), (OTHER, other)):
        prefix = mail.mailbox_prefix(first["conv"])
        assert mail.key_of("<a1@x>", prefix) == first["key"]
        assert add(c, con, addr, NOW + 10, mid="<reply@x>", In_Reply_To="<a1@x>")["conv"] == first["conv"]
        assert add(c, con, addr, NOW + 11, mid="<reply2@x>", subject="Re: 报价确认")["conv"] == first["conv"]
    assert personal["conv"].startswith(mail.outlook_prefix(PERSONAL.upper()))


def test_pull_failures_are_independent(dual, con, monkeypatch):
    c, *_ = dual
    calls = []
    monkeypatch.setattr(core.outlook_sync, "pull", lambda *a: calls.append(True) or ["Outlook：请重新授权"])
    assert c.explain(c.pull(con, NOW, print)) == "Outlook：请重新授权"
    assert len(rows(con)) == 1
    c.imap = lambda host: (_ for _ in ()).throw(OSError())
    warning = c.explain(c.pull(con, NOW, print))
    assert "Outlook" in warning and "连不上邮箱" in warning
    mail_settings.save(c.cfg, {"enabled": False})
    assert c.explain(c.pull(con, NOW, print)) == "Outlook：请重新授权"
    assert len(calls) == 3


def test_direct_reply_and_new_letter_from_outlook(dual, con):
    c, _, sent, smtp = dual
    mail_settings.save(c.cfg, {"enabled": False})
    original = add(c, con, PERSONAL)
    it = item(c, con, original)
    assert it["place"] == f"Outlook · {TO}"
    assert not c.act("send_text", con, {**it, "place": f"邮件 · {TO}"}, "不该发")["ok"]
    result = c.act("send_text", con, it, "收到")
    assert result["ok"] and smtp.sent == []
    assert sent[0][0] == PERSONAL and b"\r\n" in sent[0][1]
    reply = email.message_from_bytes(sent[0][1], policy=email.policy.default)
    assert parseaddr(reply["From"])[1] == PERSONAL and reply["In-Reply-To"] == "<a1@x>"
    outbound = con.execute("select * from messages where inbound=0").fetchone()
    assert outbound["conv"] == original["conv"]
    assert outbound["key"] == mail.key_of(result["ext_id"], mail.outlook_prefix(PERSONAL))
    assert c.write(con, it, TO, "新邮件", cc=[PERSONAL, "x@x.test"])["cc"] == ["x@x.test"]
    assert len(sent) == 2 and not smtp.sent


@pytest.mark.parametrize("changed", [{"enabled": False}, {"connected": False}, {"address": OTHER}])
def test_old_outlook_cannot_fall_back_to_other_account(dual, con, changed):
    c, auth, sent, smtp = dual
    original = add(c, con, PERSONAL)
    it = item(c, con, original)
    auth.status = lambda cfg: {"enabled": True, "connected": True, "address": PERSONAL, **changed}
    assert not c.act("send_text", con, it, "收到")["ok"]
    assert not c.write(con, it, TO, "收到", reply_to=original["key"])["ok"]
    assert not c.write(con, it, TO, "收到")["ok"]
    assert not sent and not smtp.sent


def test_mixed_thread_requires_explicit_reply(dual, con):
    c, _, sent, smtp = dual
    personal = add(c, con, PERSONAL)
    corp = add(c, con, ME)
    it = item(c, con, corp)
    con.execute("insert into item_parts(id,item_id,conv) values('b','a',?)", (personal["conv"],))
    assert not c.write(con, it, TO, "收到了")["ok"] and not sent and not smtp.sent
    assert c.write(con, it, TO, "收到了", reply_to=personal["key"])["ok"]
    assert len(sent) == 1 and not smtp.sent
    assert c.write(con, it, TO, "收到了", reply_to=corp["key"])["ok"]
    assert len(sent) == 1 and len(smtp.sent) == 1


@pytest.mark.parametrize("unknown", [False, True])
def test_graph_errors_never_auto_retry(dual, con, unknown):
    c, auth, _, smtp = dual
    it = item(c, con, add(c, con, PERSONAL))

    def failed(*a):
        raise GraphError("Outlook 发送失败", unknown)

    auth.send = failed
    result = c.act("send_text", con, it, "收到")
    assert not result["ok"] and not result.get("retry") and bool(result.get("unknown")) == unknown
    assert not smtp.sent and len(rows(con)) == 1


def test_route_after_sort_and_user_confirmation(dual, con):
    from core import actions, web
    from tests.test_mail import sorted_by_run
    c, _, sent, smtp = dual
    add(c, con, PERSONAL, NOW - 90)
    con.commit()
    sorted_by_run(c.cfg, con, c, NOW)
    cards = {i["kind"]: i for i in web.items_json(con, c.cfg)}
    assert cards["reply"]["where"] == f"Outlook · {TO}"
    assert cards["todo"]["where"].endswith("· Outlook")
    assert not sent and not smtp.sent
    assert actions.send(con, c.cfg, {"mail": c}, {}, cards["reply"]["id"], track=False)["ok"]
    assert len(sent) == 1 and not smtp.sent


def test_unexpected_failure_is_isolated_and_redacted(dual, con, monkeypatch):
    c, *_ = dual
    logs = []

    def broken(*args):
        raise ValueError("sensitive data")

    monkeypatch.setattr(core.outlook_sync, "pull", broken)
    assert "Outlook" in c.explain(c.pull(con, NOW, logs.append))
    assert len(rows(con)) == 1 and "sensitive data" not in str(logs)


def test_outlook_only_does_not_report_unconfigured_primary(dual, con, monkeypatch):
    c, *_ = dual
    monkeypatch.setattr(mail_settings, "load", lambda cfg: dict(mail_settings.DEFAULTS))
    assert c.pull(con, NOW, print) == []


def test_outlook_rejects_invalid_recipient_and_redacts_send_error(dual, con, capsys):
    c, auth, sent, smtp = dual
    it = item(c, con, add(c, con, PERSONAL))
    con.execute("update messages set sender_no='invalid'")
    assert not c.act("send_text", con, {**it, "place": "Outlook · invalid"}, "收到")["ok"]
    assert not sent and not smtp.sent

    def failed(*a):
        raise OSError("sensitive data")

    auth.send = failed
    result = c.write(con, it, TO, "收到")
    assert result["unknown"] and not result.get("retry")
    assert "sensitive data" not in str(result) + capsys.readouterr().err


def test_outlook_label_in_workflow(dual, con):
    from core import talk
    c, _, sent, smtp = dual
    original = add(c, con, PERSONAL)
    it = item(c, con, original)
    result = talk.say(con, c.cfg, {"mail": c}, it["id"], "收到", TO)
    assert result["by"] == "Outlook" and len(sent) == 1 and not smtp.sent
