"""浏览器回归使用 uv run --with playwright pytest tests/test_outlook_ui.py，需已安装 Chrome。"""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

PAGE = Path(__file__).parents[1] / "core/webui/index.html"
APP_ID = "11111111-2222-3333-4444-555555555555"
BASE = "/api/settings/outlook"
AUTH = "https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize?state=test"


def test_outlook_is_separate_from_mail():
    html = PAGE.read_text(encoding="utf-8")
    account = html.split('<section id="set-account"')[1].split("</section>")[0]
    assert account.index('id="outlook-form"') > account.index('id="mail-save"')
    outlook = account.split('id="outlook-form"')[1].split("</form>")[0]
    assert "http://localhost/outlook/callback" in outlook and 'type="password"' not in outlook
    assert 'aria-label="同步 Outlook 邮件"' in outlook


@pytest.fixture
def browser_page():
    sync = pytest.importorskip("playwright.sync_api")
    with sync.sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport={"width": 375, "height": 812})
            page.set_default_timeout(5000)
            yield page
        finally:
            browser.close()


def mock_settings(page, status, posts, *, mail=True, guest=False, login_url=AUTH):
    def serve(route):
        req, path = route.request, urlsplit(route.request.url).path
        if path == "/":
            return route.fulfill(path=PAGE)
        if req.method == "POST":
            posts.append((path, req.post_data_json))
            if path == BASE + "/login":
                status.update(mode="graph", pending=True)
                return route.fulfill(json={"ok": True, "url": login_url})
            if path in (BASE + "/browser", BASE + "/sync"):
                if status.get("connection_error"):
                    status.update(browser_ready=False, error=status["connection_error"])
                    return route.fulfill(status=400, json={"ok": False, "error": status["error"]})
                status.update(mode="browser", connected=True, browser_ready=True, enabled=True,
                              last_sync=1798142400, address="me@outlook.com", received=4, sent=2, error="")
                return route.fulfill(json={"ok": True, "received": 4, "sent": 2,
                                           "added": 0 if path.endswith("/sync") else 3})
            if path == BASE + "/enable":
                status.update(req.post_data_json)
            if path == BASE + "/disconnect":
                status.update(enabled=False, connected=False, address="")
            return route.fulfill(json={"ok": True})
        responses = {
            "/api/items": {"state": {"mail": mail}},
            "/api/account": {"bff": {}, "was": {}, "guest": guest},
            "/api/settings/mail": {"enabled": True, "address": "company@example.org", "skip_from": [],
                                   "has_password": True},
            BASE: status,
        }
        return route.fulfill(json=responses.get(path, {}))

    page.context.route("**/*", serve)
    page.goto("https://me.invalid/#settings/account")


def test_outlook_account_flow(browser_page):
    page, status, posts = browser_page, {"connected": False, "client_id": ""}, []
    mock_settings(page, status, posts)
    page.click("#outlook-edit")
    page.click("#outlook-graph > summary")
    page.fill("#outlook-client", APP_ID)
    assert page.locator("#settings-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    with page.expect_popup() as popup:
        page.click("#outlook-login")
    assert popup.value.url == AUTH
    assert posts == [(BASE + "/login", {"client_id": APP_ID})]
    page.click("#settings-close")
    status.update(pending=False, enabled=True, connected=True, address="me@outlook.com", client_id=APP_ID)
    with page.expect_request("**/api/pull"):
        page.click("#more-menu")
        page.click("#open-settings")
        page.click("#settings-account")
    page.get_by_text("me@outlook.com", exact=False).wait_for()
    page.locator("#outlook-enabled").uncheck()
    page.get_by_text("已暂停", exact=False).wait_for()
    assert (BASE + "/enable", {"enabled": False}) in posts
    page.click("#outlook-edit")
    page.click("#outlook-disconnect")
    assert not any(path.endswith("/disconnect") for path, _ in posts)
    page.click("#outlook-disconnect")
    page.locator("#outlook-enabled").wait_for(state="hidden")
    assert (BASE + "/disconnect", {}) in posts
    assert page.locator("#mail-enabled").is_checked()
    assert all(path != "/api/settings/mail" for path, _ in posts)


def test_outlook_disallowed_url(browser_page):
    page = browser_page
    mock_settings(page, {"client_id": APP_ID, "connected": False}, [], login_url="https://login.microsoftonline.com.example.org/")
    page.click("#outlook-edit")
    page.click("#outlook-graph > summary")
    page.click("#outlook-login")
    page.locator("#outlook-error").wait_for()
    assert len(page.context.pages) == 1


@pytest.mark.parametrize("mail, guest", [(False, False), (True, True)])
def test_no_outlook_if_mail_unavailable(browser_page, mail, guest):
    page = browser_page
    mock_settings(page, {}, [], mail=mail, guest=guest)
    page.get_by_text("收企微消息", exact=True).wait_for()
    page.locator("#account-bff-state").get_by_text("没填", exact=True).wait_for()
    assert not page.locator("#outlook-form").is_visible()


def test_poll_login_result_and_resume(browser_page):
    page, posts = browser_page, []
    status = {"connected": True, "address": "me@outlook.com", "enabled": False, "client_id": APP_ID}
    page.set_viewport_size({"width": 1200, "height": 780})
    mock_settings(page, status, posts)
    with page.expect_request("**/api/pull"):
        page.locator("#outlook-enabled").check()
    assert posts[0] == (BASE + "/enable", {"enabled": True})
    page.click("#outlook-edit")
    assert not page.locator("#outlook-browser").is_visible()
    with page.expect_popup():
        page.click("#outlook-login")
    page.locator("#outlook-link").wait_for()
    assert page.locator("#outlook-link").get_attribute("href") == AUTH
    status.update(pending=False, error="已取消登录")
    page.get_by_text("已取消登录", exact=True).wait_for()
    assert page.locator("#outlook-enabled").is_checked()
    assert page.locator("#outlook-link").get_attribute("href") is None
    assert posts.count(("/api/pull", {})) == 1



def test_browser_default_sync_pause_disconnect(browser_page):
    page, posts = browser_page, []
    status = {"connected": False, "mode": "browser", "browser_ready": False, "client_id": APP_ID}
    mock_settings(page, status, posts)
    page.click("#outlook-edit")
    assert not page.locator("#outlook-client").is_visible()
    assert not page.locator("#outlook-login").is_visible()
    assert "调试权限" in page.inner_text("#outlook-connect-info")
    page.get_by_role("button", name="连接当前 Chrome").click()
    page.locator("#outlook-now").get_by_text("me@outlook.com", exact=False).wait_for()
    assert posts == [(BASE + "/browser", {})]
    assert page.locator("#outlook-enabled").is_checked()
    assert not page.locator("#outlook-graph").is_visible()
    assert not page.locator("#outlook-connect-info").is_visible()
    page.click("#outlook-stats summary")
    assert "收件箱 4" in page.inner_text("#outlook-stats") and "已发送 2" in page.inner_text("#outlook-stats")
    assert "新增 3" in page.inner_text("#outlook-stats")
    assert page.locator("#settings-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.get_by_role("button", name="立即同步").click()
    page.get_by_text("新增 0", exact=False).wait_for()
    assert "已同步" in page.inner_text("#outlook-time")
    assert posts[-1] == (BASE + "/sync", {})
    page.locator("#outlook-enabled").uncheck()
    page.locator("#outlook-now").get_by_text("已暂停", exact=False).wait_for()
    assert not page.locator("#outlook-sync").is_visible()
    page.click("#outlook-disconnect")
    page.click("#outlook-disconnect")
    page.locator("#outlook-now").get_by_text("未连接").wait_for()
    page.click("#outlook-edit")
    assert page.locator("#outlook-browser").is_visible()
    assert not page.locator("#outlook-stats").is_visible()
    assert page.locator("#mail-enabled").is_checked()
    assert all(path.startswith(BASE + "/") for path, _ in posts)


def test_browser_reconnect_after_failed_sync(browser_page):
    page, posts = browser_page, []
    status = {"connected": True, "enabled": True, "mode": "browser", "browser_ready": True,
              "address": "me@outlook.com", "connection_error": "请重新打开 Outlook 网页"}
    mock_settings(page, status, posts)
    page.click("#outlook-edit")
    page.click("#outlook-sync")
    page.get_by_text("请重新打开 Outlook 网页").wait_for()
    assert page.locator("#outlook-connect-info").is_visible()
    assert "需要重连" in page.inner_text("#outlook-now")
    assert not page.locator("#outlook-sync").is_visible()
    assert not page.locator("#outlook-graph").is_visible()
    status.pop("connection_error")
    page.get_by_role("button", name="重新连接 Chrome").click()
    page.get_by_role("button", name="立即同步").wait_for()
    assert not page.locator("#outlook-error").is_visible()
    assert posts == [(BASE + "/sync", {}), (BASE + "/browser", {})]


def test_browser_preview_is_text_limited_to_three(browser_page):
    page, posts = browser_page, []
    status = {"connected": True, "enabled": True, "mode": "browser", "browser_ready": True,
              "address": "me@outlook.com", "received": 8, "sent": 2, "last_sync": 1798142400,
              "preview": [{"subject": f"主题{i}<img src=x>" + "长" * 60, "sender": f"邮件{i}",
                           "at": 1798142400, "unread": i == 0} for i in range(5)]}
    mock_settings(page, status, posts)
    page.click("#outlook-edit")
    preview = page.locator("#outlook-preview")
    preview.wait_for()
    assert preview.get_by_text("待补全", exact=True).count() == 3
    assert preview.locator("li").count() == 3 and preview.locator("img").count() == 0
    assert "邮件0" in preview.inner_text() and "主题0<img src=x>" in preview.inner_text()
    assert preview.get_by_role("img", name="未读").count() == 1 and "邮件3" not in preview.inner_text()
    assert page.locator("#settings-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not posts


@pytest.mark.parametrize("width, scheme", [(320, "light"), (375, "dark"), (1200, "light")])
def test_browser_compact_settings(browser_page, width, scheme):
    page, posts = browser_page, []
    page.set_viewport_size({"width": width, "height": 800})
    page.emulate_media(color_scheme=scheme)
    status = {"connected": True, "mode": "browser", "browser_ready": True, "enabled": True,
              "address": "personal.inbox@outlook.com", "last_sync": 1798142400, "added": 0,
              "received": 9, "sent": 0, "full": 1,
              "preview": [{"key": "a"*40, "full": True, "unread": True, "sender": "mail@example.org",
                           "subject": "订单确认" * 20, "at": 1798142399}]}
    mock_settings(page, status, posts)
    page.click("#outlook-edit")
    visible = page.inner_text("#outlook-more")
    assert all(x not in visible for x in ("调试权限", "下载功能", "断开后", "新增 0", "已发送 0", "全文 1"))
    assert all(x in visible for x in ("同步", "订单确认", "查看原文", "断开连接"))
    assert page.locator("#outlook-form").bounding_box()["height"] < 300
    assert page.locator("#outlook-now").bounding_box()["height"] < 30
    assert page.locator("#settings-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.click("#outlook-stats summary")
    assert "收件箱 9" in page.inner_text("#outlook-stats")
    assert "新增 0" in page.inner_text("#outlook-stats")
    page.click("#outlook-disconnect")
    assert page.locator("#outlook-note").is_visible()
    assert not posts
