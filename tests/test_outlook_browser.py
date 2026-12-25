import json
import threading
import time
from pathlib import Path

import pytest

from core import mail_settings, outlook_auth, outlook_chrome, outlook_sync, store, web
from tests import test_mail
from tests.test_web import call

mcfg = test_mail.mcfg
BASE = "/api/settings/outlook"
ME = "person@outlook.test"
NOW = int(time.time())
ROW = {"id": "conversation-A", "at": NOW - 240, "email": "other@test.example", "sender": "Other", "subject": "确认订单",
           "preview": "请核对订单", "unread": True}


@pytest.fixture
def session(monkeypatch, mcfg, con):
    mcfg.config_sources = ['mail']
    m = test_mail.conn_with(mcfg)
    state = {"live": False, "address": ME, "inbox": [ROW], "sent": [], "other": []}
    monkeypatch.setattr(outlook_chrome, "connected", lambda: state["live"])
    monkeypatch.setattr(outlook_chrome, "connect", lambda: state.update(live=True))
    monkeypatch.setattr(outlook_chrome, "disconnect", lambda: state.update(live=False))

    def run(fn, mode, *args, url=""):
        assert state["live"]
        if mode == "inbox":
            state["offset"] = args[-1]
            return {"address": state["address"], "rows": state["inbox"], "other": True}
        assert url.startswith("https://outlook.live.com/mail/")
        return {"address": state.get("extra_account", ME), "rows": state["other"], "sent": state["sent"]}
    monkeypatch.setattr(outlook_chrome, "run", run)
    with web.make_server(web.App(mcfg, {"mail": m}, None), 0) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{srv.server_port}", state, m
        srv.shutdown()


def test_browser_e2e(session, con, mcfg):
    base, state, m = session
    old = mail_settings.load(mcfg)
    state["other"] = [dict(ROW, id="other", email="no-reply@service.test", preview="消息通知")]
    state["sent"] = [dict(ROW, id="sent-1", subject="回复", unread=False)]
    assert call(base, BASE)[1]["mode"] == "browser"
    assert call(base, BASE + "/browser", {}, origin="https://outside.test")[0] == 403
    result = call(base, BASE + "/browser", {})[1]
    assert result["ok"] and result["received"] == 2 and result["sent"] == 1 and result["added"] == 3
    status = call(base, BASE)[1]
    assert status["browser_ready"] and status["address"] == ME and len(status["preview"]) == 2
    assert call(base, BASE + "/login", {"client_id":"11111111-2222-3333-4444-555555555555"})[0] == 400
    rows = test_mail.rows(con)
    assert len(rows)==3 and all(":web-" in r["conv"] for r in rows)
    assert sum(r["inbound"] for r in rows) == 2
    assert con.execute("select count(*) from events where kind='msg'").fetchone()[0] == 1
    state["inbox"] = [{**ROW, "unread": False}]
    assert call(base, BASE + "/sync", {})[1]["added"] == 0
    state["inbox"] = [dict(ROW, at=NOW-20, preview="后续内容")]
    assert not outlook_sync.pull(m, con, NOW, print)
    assert len(test_mail.rows(con)) == 4
    assert call(base, BASE + "/enable", {"enabled": False})[0] == 200
    assert call(base, BASE + "/sync", {})[0] == 400
    assert call(base, BASE + "/disconnect", {})[0] == 200
    assert not state["live"] and not call(base, BASE)[1]["connected"]
    assert len(test_mail.rows(con)) == 4 and old == mail_settings.load(mcfg)


def test_no_wrong_account_or_silent_overwrite(session, con, mcfg):
    base, state, m = session
    state["extra_account"] = "wrong@example.org"
    assert call(base, BASE+"/browser", {})[0] == 400
    assert not test_mail.rows(con)
    state["extra_account"] = ME
    assert call(base, BASE+"/browser", {})[0] == 200
    state["address"] = "someone@outlook.test"
    state["inbox"] = [dict(ROW, id="wrong")]
    assert call(base, BASE+"/sync", {})[0] == 400
    assert len(test_mail.rows(con)) == 1 and outlook_auth.status(mcfg)["address"] == ME
    state["live"] = False
    assert outlook_sync.pull(m, con, NOW, print) and not state["live"]
    assert call(base, BASE+"/disconnect", {})[0] == 200
    outlook_auth._save(mcfg, {"address": ME, "refresh_token": "test", "enabled": True})
    assert call(base, BASE+"/browser", {})[0] == 400
    assert outlook_auth.status(mcfg)["mode"] == "graph" and not state["live"]


def test_skip_sensitive_and_invalid(session, con):
    base, state, _ = session
    state["inbox"] = [dict(ROW, id=str(i), preview=text) for i, text in enumerate(
        ("Your verification code is 123456", "点击此处登录 https://example.org/hidden",
         "Use this link to sign in", "重置密码", "Your temporary password is private"))]
    state["inbox"] += [dict(ROW, at=NOW-86400*7), dict(ROW, at=None)]
    assert call(base, BASE+"/browser", {})[1]["added"] == 0
    assert not test_mail.rows(con)
    assert not call(base, BASE)[1]["preview"]
    assert "hidden" not in json.dumps(call(base, BASE)[1])
    store.meta_set(con, "paused", 1)
    con.commit()
    assert call(base, BASE+"/sync", {})[0] == 400


def test_dom_reader():
    sync = pytest.importorskip("playwright.sync_api")
    reader = (Path(__file__).parents[1] / "core/webui/outlook_reader.js").read_text()
    with sync.sync_playwright() as pw:
        chrome = pw.chromium.launch(channel="chrome")
        page = chrome.new_page()
        page.set_content("""
          <div role="treeitem" aria-level="1" title="person@outlook.test">person@outlook.test</div>
          <div role="treeitem" aria-selected="true" title="Inbox - 1 item">Inbox</div>
          <div role="treeitem" title="Sent Items - 0 items">Sent Items</div>
          <button role="tab" aria-selected="true">Focused</button><button role="tab">Other</button>
          <div role="listbox"><div role="option" data-convid="one" aria-label="Unread A">
          <span class="avatar">A</span><span class="v" title="a@example.com">Alice</span>
          <span class="v">Invoice</span><span class="v" title="Thu 12/24/2026 6:55 AM">6:55</span>
          <span class="v">Payment required</span></div></div>""")
        data = page.evaluate(reader, "inbox")
        assert data["address"] == ME and data["other"] and data["complete"] and data["emptySent"]
        r, = data["rows"]
        assert r["sender"] == "Alice" and r["subject"] == "Invoice" and r["preview"] == "Payment required"
        assert r["unread"] and r["at"] and r["email"] == "a@example.com"
        chrome.close()


def test_browser_release_and_graph_thread_partition(session, mcfg, con):
    base, state, m = session
    assert call(base, BASE+"/browser", {})[0] == 200
    reply = test_mail.eml(frm="Other <other@test.example>", to=ME, subject="Re: 确认订单")
    graph = m.to_message(con, reply, NOW, False, ME, outlook=True)
    assert ":web-" not in graph["conv"]
    assert call(base, BASE+"/enable", {"enabled": False})[0] == 200
    assert not state["live"]
    assert call(base, BASE+"/enable", {"enabled": True})[0] == 200
    assert not state["live"]
    assert call(base, BASE+"/browser", {})[0] == 200
    assert call(base, "/api/settings/cap", {"name":"mail", "on":False})[0] == 200
    assert not state["live"]


def test_only_main_tab_needed_for_complete_inbox(session, monkeypatch, con):
    base, state, _ = session
    def run(fn, mode, *args, url=""):
        assert mode == "inbox" and not url
        return {"address": ME, "rows": [ROW], "complete": True, "emptySent": True}
    monkeypatch.setattr(outlook_chrome, "run", run)
    assert call(base, BASE+"/browser", {})[1]["added"] == 1
    assert call(base, BASE+"/sync", {})[1]["added"] == 0


def test_auxiliary_failure_preserves_inbox(session, monkeypatch, con):
    base, state, _ = session
    def run(fn, mode, *args, url=""):
        if mode == "inbox":
            return {"address": ME, "rows": [ROW], "other": True, "category": "focus"}
        return {"error": "tabs"}
    monkeypatch.setattr(outlook_chrome, "run", run)
    assert call(base, BASE+"/browser", {})[1]["added"] == 1
    assert "分类" in call(base, BASE)[1]["warning"]


def test_retry_sender_and_partial_sent(session, monkeypatch, con):
    base, state, _ = session
    def run(fn, mode, *args, url=""):
        if mode == "inbox":
            return {"address": ME, "rows": state["inbox"]}
        return {"address": ME, "rows": [dict(ROW, id="other")], "sent": [], "partial": "sent"}
    monkeypatch.setattr(outlook_chrome, "run", run)
    state["inbox"] = [dict(ROW, email="")]
    result = call(base, BASE+"/browser", {})[1]
    assert result["added"] == 1 and "已发送" in result["warning"]
    state["inbox"] = [ROW]
    assert call(base, BASE+"/sync", {})[1]["added"] == 1
    assert len(test_mail.rows(con)) == 2


def test_reader_keeps_other_when_sent_folder_missing():
    sync = pytest.importorskip("playwright.sync_api")
    reader = (Path(__file__).parents[1] / "core/webui/outlook_reader.js").read_text()
    with sync.sync_playwright() as pw:
        chrome = pw.chromium.launch(channel="chrome")
        page = chrome.new_page()
        page.set_content("""
          <div role="treeitem" aria-level="1" title="person@outlook.test">Account</div>
          <div role="treeitem" aria-selected="true" title="Inbox - 2 items">Inbox</div>
          <button role="tab" aria-selected="true" id="focused">Focused</button>
          <button role="tab" onclick="focused.setAttribute('aria-selected','false');
          this.setAttribute('aria-selected','true');document.querySelector('div[role=listbox]').innerHTML=alternate.innerHTML;">Other</button>
          <div role="listbox"><div role="option" data-convid="one">Focused</div></div>
          <template id="alternate"><div role="option" data-convid="two">
          <span class="v" title="alice@example.com">Alice</span>
          <span class="v">Check</span><span class="v" title="Thu 12/24/2026 6:55 AM">6:55</span>
          <span class="v">Preview</span></div></template>""")
        result = page.evaluate(f"() => ({reader})('extra', 'person@outlook.test', 'focus')")
        assert result["rows"][0]["id"] == "two" and result["partial"] == "sent"
        assert result["sent"] == []
        assert page.evaluate(f"() => ({reader})('inbox', 'different@outlook.test')") == {"error":"account"}
        chrome.close()


def test_web_clock_uses_mailbox_zone_not_computer_zone():
    sync = pytest.importorskip("playwright.sync_api")
    reader = (Path(__file__).parents[1] / "core/webui/outlook_reader.js").read_text()
    with sync.sync_playwright() as pw:
        chrome = pw.chromium.launch(channel="chrome")
        page = chrome.new_page(timezone_id="America/Los_Angeles")
        page.set_content("""
          <div role="treeitem" aria-level="1" title="person@outlook.test">Account</div>
          <div role="treeitem" aria-selected="true" title="Inbox - 1 item">Inbox</div>
          <div role="listbox"><div role="option" data-convid="one">
          <span class="v" title="person@example.com">Sender</span><span class="v">Hello</span>
          <span class="v" title="Fri 12/25/2026 9:43 AM">9:43 AM</span></div></div>""")
        def at(offset):
            return page.evaluate(f"offset => ({reader})('inbox', '', '', offset)", offset)["rows"][0]
        import calendar
        expected = calendar.timegm((2026,12,25,9,43,0))
        assert at(0)["at"] == expected
        assert at(480)["at"] == expected - 8*3600
        assert at(None)["at"] == expected + 8*3600
        assert at(0)["legacyAt"] == at(None)["at"]
        assert page.evaluate(f"() => ({reader})('inbox','','')")["rows"][0]["at"] == expected
        chrome.close()


def test_corrected_clock_keeps_legacy_key(session, con, mcfg):
    base, state, _ = session
    assert call(base, BASE+"/browser", {})[1]["added"] == 1
    mcfg.extra = {**mcfg.extra, "outlook":{"web_utc_offset_minutes":0}}
    state["inbox"] = [dict(ROW, legacyAt=ROW["at"], at=ROW["at"]-8*3600)]
    assert call(base, BASE+"/sync", {})[1]["added"] == 0
    assert state["offset"] == 0
    assert len(test_mail.rows(con)) == 1
    state["inbox"] = [dict(ROW, legacyAt=ROW["at"]+60, at=ROW["at"]-8*3600+60)]
    assert call(base, BASE+"/sync", {})[1]["added"] == 1
