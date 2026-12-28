"""Outlook 网页邮件只读本机缓存，不需要登录或访问真实邮箱。"""
import json
import urllib.error
import urllib.request

import pytest

from core import outlook_auth
from core.connectors.mail import outlook_prefix
from tests import test_mail_files_web as files
from tests import test_outlook_ui as ui
from tests.test_web import call

server = files.server
mail_web = files.mail_web
browser_page = ui.browser_page
ADDRESS = "person@outlook.test"
CONV = outlook_prefix(ADDRESS) + "web-" + "b" * 24
MESSAGE = ui.BASE + "/message/" + files.KEY


@pytest.fixture
def web_mail(mail_web, con, monkeypatch):
    base, app = mail_web
    state = {"connected": True, "enabled": True, "mode": "browser", "address": ADDRESS, "browser_ready": False}
    monkeypatch.setattr(outlook_auth, "status", lambda cfg: state)
    with con:
        con.execute("update messages set conv=?, content=? where key=?", (CONV, "完整正文\n13812345678", files.KEY))
    return base, app, state


def test_local_detail_is_read_only_and_same_origin(web_mail, con):
    base, _, _ = web_mail
    before = con.execute("select * from messages").fetchall()
    with urllib.request.urlopen(base + MESSAGE, timeout=5) as response:
        assert response.headers["Cache-Control"] == "no-store"
        data = json.load(response)
    message = data["message"]
    assert message["text"] == "完整正文\n138****5678" and "conv" not in message
    assert message["attachments"][0]["url"] == files.URL + "0"
    assert con.execute("select * from messages").fetchall() == before
    for path in (MESSAGE[:-1], MESSAGE + "?x", MESSAGE + "/1", MESSAGE.replace(files.KEY, "g" * 40)):
        assert call(base, path)[0] == 404
    assert call(base, MESSAGE, origin="https://outside.test")[0] == 403
    req = urllib.request.Request(base + MESSAGE, headers={"Sec-Fetch-Site": "cross-site"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert exc.value.code == 403


def test_detail_and_cached_files_are_bound_to_current_mailbox(web_mail, con):
    base, app, state = web_mail
    for field, value in (("enabled", False), ("connected", False), ("mode", "graph"), ("address", "other@outlook.test")):
        original = state[field]
        state[field] = value
        for path in (MESSAGE, files.URL + "0"):
            assert call(base, path)[0] == 404
        state[field] = original
    for conv in ("m:1", outlook_prefix(ADDRESS) + "graph", outlook_prefix("b@outlook.test") + "web-a"):
        with con:
            con.execute("update messages set conv=?", (conv,))
        assert call(base, MESSAGE)[0] == 404
    with con:
        con.execute("update messages set conv=?", (CONV,))
    app.cfg.guest = True
    assert call(base, MESSAGE)[0] == 404
    app.cfg.guest = False
    app.cfg.sources = []
    assert call(base, MESSAGE)[0] == 404
    app.cfg.sources = ["mail"]
    app.conns = {}
    assert call(base, MESSAGE)[0] == 404


def test_expanding_cached_message_shows_safe_text_pictures_and_download(browser_page):
    page, posts = browser_page, []
    status = {"connected": True, "enabled": True, "mode": "browser", "browser_ready": True,
              "address": ADDRESS, "received": 6, "sent": 3, "full": 4, "last_sync": 1798142400,
              "warning": "其他分类未同步", "preview": [
                  {"subject": "采购单", "sender": "甲", "unread": True, "key": files.KEY, "full": True},
                  {"subject": "回信", "sender": "乙", "key": "b" * 40, "full": False}]}
    ui.mock_settings(page, status, posts)
    page.route("**" + MESSAGE, lambda r: r.fulfill(json={"message": {
        "key": files.KEY, "text": "明细\n<img src=x>\n" + "长" * 7000 + "末尾",
        "attachments": [{"name": "图.png", "image": True, "url": files.URL + "0"},
                        {"name": "外链", "image": True, "url": "https://example.org/tracker.png"},
                        {"name": "伪造", "image": False, "url": "javascript:alert(1)"},
                        {"name": "合同.pdf", "image": False, "url": files.URL + "1"}]}}))
    page.route("**" + files.URL + "0", lambda r: r.fulfill(body=files.PNG, content_type="image/png"))
    page.click("#outlook-edit")
    preview = page.locator("#outlook-preview")
    preview.wait_for()
    assert page.get_by_text("其他分类未同步").is_visible()
    page.click("#outlook-stats summary")
    stats = page.inner_text("#outlook-stats")
    assert all(word in stats for word in ("收件箱 6", "已发送 3", "全文 4"))
    assert "查看摘要" in preview.inner_text()
    assert not preview.locator("img").count()
    preview.get_by_text("查看原文", exact=True).click()
    preview.get_by_text("末尾", exact=False).wait_for()
    assert "<img src=x>" in preview.inner_text() and preview.locator("img").count() == 1
    preview.locator("img").scroll_into_view_if_needed()
    page.wait_for_function("document.querySelector('#outlook-preview img')?.naturalWidth === 1")
    assert preview.get_by_role("link", name="下载 合同.pdf").get_attribute("href") == files.URL + "1"
    assert not preview.locator('a[href^="javascript:"]').count()
    assert page.locator("#settings-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    assert preview.get_by_role("img", name="未读").count() == 1 and not posts
    page.locator("#outlook-enabled").uncheck()
    page.locator("#outlook-now").get_by_text("已暂停", exact=False).wait_for()
    assert not preview.locator("img").count() and not preview.get_by_text("查看原文").count()
