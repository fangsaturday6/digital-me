from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from core import outlook_auth, outlook_sync
from core.connectors.mail import Mail

NOW = 1_900_000_000
ME = "alice@outlook.com"
NEXT = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$skiptoken=a%2Bb%3D&$top=20"


def iso(at):
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def addr(name, email):
    return {"emailAddress": {"name": name, "address": email}}


def msg(mid="first", at=NOW-15, mine=False, **kwargs):
    alice, other = addr("爱丽丝", ME), addr("李, 鑫", "li@example.com")
    return {"id": mid, "internetMessageId": f"<{mid}@example.com>", "subject": "报价",
            "from": alice if mine else other, "toRecipients": [other if mine else alice],
            "sentDateTime" if mine else "receivedDateTime": iso(at),
            "body": {"contentType": "html", "content": "<p>请报价</p>"}, **kwargs}


@pytest.fixture
def session(monkeypatch, cfg, con):
    state = {"connected": True, "address": ME, "enabled": True}
    monkeypatch.setattr(outlook_auth, "status", lambda c: state)
    calls, logs, results = [], [], []

    def graph(c, address, path):
        assert address == state["address"]
        assert not con.in_transaction
        calls.append(path)
        value = results.pop(0) if results else []
        if isinstance(value, Exception):
            raise value
        return {"value": value} if isinstance(value, list) else value

    monkeypatch.setattr(outlook_auth, "graph", graph)

    def pull(*pages, now=NOW):
        results.extend(pages)
        return outlook_sync.pull(Mail(cfg), con, now, logs.append)

    return state, calls, logs, pull


def rows(con):
    return [dict(r) for r in con.execute("select * from messages order by msg_time")]


def test_paged_both_folders_incremental_and_scoped(con, session):
    state, calls, _logs, pull = session
    reply = msg("second", NOW-5, True, subject="Re: 报价", internetMessageHeaders=[
        {"name": "In-Reply-To", "value": "<first@example.com>"}],
        body={"contentType": "text", "content": "可以\n\n---- 原始邮件 ----\n请报价"})
    assert not pull({"value": [msg(hasAttachments=True)], "@odata.nextLink": NEXT}, [msg()], [reply])
    assert calls[1] == NEXT.split("/v1.0")[1]
    assert "/inbox/" in calls[0] and "/sentitems/" in calls[2]
    query = parse_qs(urlsplit(calls[0]).query)
    assert iso(NOW - 3*86400) in query["$filter"][0]
    assert "internetMessageHeaders" in query["$select"][0]
    assert "attachments" not in query["$select"][0].split(",")
    one, two = rows(con)
    assert one["sender_no"] == "li@example.com" and one["at_me"]
    assert "请报价" in one["content"] and "附件" in one["content"]
    assert not two["inbound"] and "请报价" in two["quoted"]
    assert one["conv"] == two["conv"] and one["conv"].startswith("o:")
    assert not pull([msg()], [], now=NOW+120) and len(rows(con)) == 2
    assert iso(NOW - 3*86400) not in parse_qs(urlsplit(calls[3]).query)["$filter"][0]
    state["address"] = "b@outlook.com"
    assert not pull([msg()])
    assert calls[0] == calls[-2] and len(rows(con)) == 3
    assert len({r["conv"] for r in rows(con)}) == 2


def test_filters_and_safe_logs(con, session):
    _state, _calls, logs, pull = session
    candidates = [msg("old", NOW-4*86400), msg("me", **{"from": addr("Me", ME.upper())}),
                  msg("bulk", internetMessageHeaders=[{"name": "List-Unsubscribe", "value": "uns"}]),
                  msg("auto", **{"from": addr("服务", "noreply@example.org")}),
                  msg("otp", subject="您的验证码 530987"), msg("other", body={"contentType": "text",
                    "content": "Your security code is 392130."}), msg("bad", receivedDateTime="private"),
                  msg("ok", internetMessageId=None, ccRecipients=[addr("张三", "cc@example.org")])]
    assert not pull(candidates)
    assert not pull(candidates, now=NOW+120)
    row, = rows(con)
    assert "张三" in row["content"]
    assert all(x not in str(logs) for x in ("530987", "private", "392130", "请报价", ME))


@pytest.mark.parametrize("bad", ["https://example.org/v1.0/me/mailFolders/inbox/messages?$skip=1",
                                  NEXT.replace("inbox", "inbox/../other"), NEXT.replace("https:", "http:"),
                                  NEXT.replace(".com/", ".com@evil.org/"), NEXT + "#foo"])
def test_untrusted_page_links_not_followed(session, bad):
    _, calls, logs, pull = session
    errors = pull({"value": [], "@odata.nextLink": bad})
    assert errors and errors[0].startswith("Outlook：") and len(calls) == 2
    assert bad not in str(errors) + str(logs)


def test_disabled_or_disconnected(session):
    state, calls, _, pull = session
    state["enabled"] = False
    assert not pull()
    state.update(connected=False, enabled=True)
    assert not pull()
    assert not calls


def test_retry_does_not_advance_failed_folder_cursor(con, session):
    _, calls, _logs, pull = session
    errors = pull({"value": [msg()], "@odata.nextLink": NEXT},
                  outlook_auth.OutlookError("请重新登录"), [msg("sent", mine=True)])
    assert "请重新登录" in " ".join(errors)
    assert any(not m["inbound"] for m in rows(con))
    assert not pull([msg()], now=NOW+120)
    assert iso(NOW-3*86400) in parse_qs(urlsplit(calls[3]).query)["$filter"][0]
    assert len(rows(con)) == 2


def test_resume_after_page_limit(con, session, monkeypatch):
    monkeypatch.setattr(outlook_sync, "PAGE_LIMIT", 1)
    _, calls, _, pull = session
    assert not pull({"value": [msg()], "@odata.nextLink": NEXT})
    assert not pull([msg("second")], now=NOW+120)
    assert calls[2] == NEXT.split("/v1.0")[1] and len(rows(con)) == 2
    assert not pull(now=NOW+240)
    assert calls[4] != calls[2]


def test_corrupt_graph_response_keeps_cursor(session):
    _, calls, logs, pull = session
    assert pull({"value": "invalid response"})
    assert not pull(now=NOW+120)
    assert iso(NOW-3*86400) in parse_qs(urlsplit(calls[2]).query)["$filter"][0]
    assert "invalid response" not in str(logs)


def test_disconnect_while_pulling_does_not_persist(session, con, monkeypatch):
    state, _, _, pull = session
    def graph(*args):
        state["enabled"] = False
        return {"value": [msg()]}
    monkeypatch.setattr(outlook_auth, "graph", graph)
    assert not pull()
    assert not rows(con)
    assert not con.execute("select k from meta where k like 'outlook:%'").fetchone()


def test_reject_spoofed_sender_and_keep_good_mail(session, con):
    _, _, logs, pull = session
    assert not pull([msg("spoof", **{"from": addr("A", "a@example.com, b@example.com")}), msg()])
    assert len(rows(con)) == 1
    assert "异常 1 封" in str(logs)


def test_mail_connector_keeps_identical_rfc_ids_in_both_accounts(cfg, con, monkeypatch, tmp_path):
    from core import mail_settings
    from tests.test_mail import conn_with, eml

    cfg.extra["mail"] = {"settings_file": str(tmp_path / "company.json")}
    assert mail_settings.save(cfg, {"address": "alice@corp.test", "password": "fixture"})["ok"]
    mail = conn_with(cfg, [(1, NOW-15, eml(mid="<first@example.com>"))])
    monkeypatch.setattr(outlook_auth, "status", lambda c: {"address": ME, "connected": True, "enabled": True})
    inbound = msg(internetMessageHeaders=[{"name": "Received", "value": "not copied"}])
    monkeypatch.setattr(outlook_auth, "graph", lambda c, address, path: {"value": [inbound] if "/inbox/" in path else []})
    assert not mail.pull(con, NOW, lambda text: None)
    assert not mail.pull(con, NOW+120, lambda text: None)
    assert sorted(r["conv"][:2] for r in rows(con)) == ["m:", "o:"]
