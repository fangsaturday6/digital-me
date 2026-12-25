"""网页摘要只复制到本机剪贴板，原邮箱仍可直接发。"""
from urllib.parse import urlsplit

import pytest

from core import actions, outlook_auth, store, web
from core.connectors.mail import outlook_prefix
from tests import test_mail, test_outlook_ui
from tests.test_mail import ME, NOW, FakeSmtp, conn_with, eml

mcfg = test_mail.mcfg
browser_page = test_outlook_ui.browser_page
PERSONAL = "alice@outlook.test"
TO = "zhang@corp.test"


@pytest.fixture
def mailbox(mcfg, con, monkeypatch):
    smtp, sent = FakeSmtp(), []
    c = conn_with(mcfg, smtp=smtp)
    state = {"address": PERSONAL, "connected": True, "enabled": True, "mode": "graph"}
    monkeypatch.setattr(outlook_auth, "status", lambda cfg: state)
    monkeypatch.setattr(outlook_auth, "send", lambda *args: sent.append(args))
    for ident, address in [("work", ME), ("private", PERSONAL), ("graph", PERSONAL)]:
        msg = eml(to=address, mid=f"<{ident}@example.org>")
        r = c.to_message(con, msg, NOW, False, address, outlook=address == PERSONAL)
        if ident == "private":
            r = {**r, "conv": outlook_prefix(address) + "web-1234567890123456"}
        assert store.insert_message(con, r)
        title, place = c.label(r["conv"], "mail", [r])
        con.execute("insert into items(id,kind,source,status,conv,title,place,to_name,draft,last_msg_time,link) "
                    "values(?,'reply','mail','open',?,?,?,?,?,?,?)",
                    (ident, r["conv"], title, place, TO, "私密文本", NOW, "https://wrong.invalid/"))
    con.commit()
    return c, state, smtp, sent


def test_identical_titles_never_collapse_across_accounts(mailbox, mcfg, con):
    rows = {it["id"]: it for it in web.items_json(con, mcfg)}
    assert len({it["title"] for it in rows.values()}) == 1
    assert web.counts(con, mcfg)["replies"] == 3
    assert rows["private"]["outlook"] == "browser" and not rows["private"]["to_name"]
    assert rows["graph"]["outlook"] == "graph" and rows["graph"]["to_name"]
    assert not rows["work"].get("outlook") and rows["work"]["to_name"]
    assert all("conv" not in it for it in rows.values())


@pytest.mark.parametrize("ident,mode", [("private", "graph"), ("private", "browser"), ("graph", "browser")])
def test_never_report_sent_or_fall_back(mailbox, mcfg, con, ident, mode):
    c, state, smtp, sent = mailbox
    state["mode"] = mode
    it = store.get_item(con, ident)
    assert not next(i for i in web.items_json(con, mcfg) if i["id"] == ident)["to_name"]
    result = actions.send(con, mcfg, {"mail": c}, {}, ident, track=False)
    assert not result["ok"] and "Outlook" in result["error"]
    assert store.get_item(con, ident)["status"] == "open"
    assert not c.write(con, it, TO, "文本")["ok"]
    key = con.execute("select key from messages where conv=?", (it["conv"],)).fetchone()[0]
    assert not c.write(con, it, TO, "文本", reply_to=key)["ok"]
    assert not smtp.sent and not sent
    assert actions.send(con, mcfg, {"mail": c}, {}, "work", track=False)["ok"]
    assert len(smtp.sent) == 1 and not sent


def test_browser_copy_only_opens_fixed_outlook_page(mailbox, browser_page, mcfg, con):
    page = browser_page
    page.set_viewport_size({"width": 1280, "height": 860})
    posts, opened = [], []
    items = web.items_json(con, mcfg)
    page.add_init_script("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async x => window.copied = x}})")

    def serve(route):
        req, url = route.request, urlsplit(route.request.url)
        if url.hostname != "me.invalid":
            opened.append(req.url)
            return route.fulfill(body="mock")
        if url.path == "/":
            return route.fulfill(path=test_outlook_ui.PAGE)
        if req.method == "POST":
            posts.append(url.path)
        if url.path == "/api/items":
            return route.fulfill(json={"items": items, "state": {"mail": True}})
        return route.fulfill(json={})

    page.context.route("**/*", serve)
    page.goto("https://me.invalid/#replies")
    page.locator("#conv-work").wait_for()
    assert page.locator("#conv-list [role=option]").count() == 3
    page.evaluate("openNotice('private')")
    page.locator("#private-copy").wait_for()
    assert not page.locator("#private-send").count()
    page.fill("#reply-text", "不能进入 URL 的草稿")
    with page.expect_popup() as popup:
        page.click("#private-copy")
    assert popup.value.url == "https://outlook.live.com/mail/"
    assert opened == ["https://outlook.live.com/mail/"]
    assert page.evaluate("window.copied") == "不能进入 URL 的草稿"
    assert not any(p.endswith("/send") for p in posts)
    assert page.locator("#reply-text").input_value() == "不能进入 URL 的草稿"
    page.locator("#conv-work").click()
    page.locator("#work-send").wait_for()
