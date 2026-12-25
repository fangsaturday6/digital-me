"""邮件附件只由这封本地邮件的编号和序号取，页面保留正文。"""
import base64
import hashlib
import json
import urllib.error
import urllib.request
from urllib.parse import unquote

import pytest

from core import store
from tests.test_outlook_ui import browser_page  # noqa: F401
from tests.test_web import call, server  # noqa: F401

KEY = "a" * 40
URL = f"/mail-files/{KEY}/"
PDF = b"%PDF-1.4\n%%EOF"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


@pytest.fixture
def mail_web(server, cfg, con):  # noqa: F811
    base, app = server
    cfg.sources = ["mail"]
    app.conns = {"mail": object()}
    cache = cfg.data_dir / "media" / "mail"
    cache.mkdir(parents=True)

    def blob(data, ext):
        p = cache / f"{hashlib.sha256(data).hexdigest()}.{ext}"
        p.write_bytes(data)
        return p.name

    files = [{"name": "截图.png", "blob": blob(PNG, "png")},
             {"name": "报价13812345678.pdf", "blob": blob(PDF, "pdf")},
             {"name": "包.zip", "error": "不支持"},
             {"name": "丢失.pdf", "blob": "3" * 64 + ".pdf"}]
    store.insert_message(con, {"key": KEY, "source": "mail", "conv": "m:1", "channel": "mail", "sender": "同事",
                               "msg_time": 1, "msg_type": "text", "inbound": 1, "content": "请看截图",
                               "mail_files": json.dumps(files)})
    con.execute("insert into items(id,kind,source,conv,status,last_msg_time,title,place) "
                "values('t','todo','mail','m:1','open',1,'报价确认','来自 同事')")
    con.commit()
    return base, app


def test_mail_message_links_and_content(mail_web):
    base, _ = mail_web
    msg = call(base, "/api/items/t/msgs")[1]["msgs"][0]
    assert msg["text"] == "请看截图"
    image, file, skipped, missing = msg["attachments"]
    assert image == {"name": "截图.png", "image": True, "url": URL + "0"}
    assert file == {"name": "报价138****5678.pdf", "image": False, "url": URL + "1"}
    assert skipped == {"name": "包.zip", "error": "不支持"}
    assert missing["error"] and "url" not in missing
    for item, mime, data in [(image, "image/png", PNG), (file, "application/octet-stream", PDF)]:
        with urllib.request.urlopen(base + item["url"], timeout=5) as res:
            assert res.read() == data and res.headers["Content-Type"] == mime
            assert res.headers["X-Content-Type-Options"] == "nosniff"
            assert res.headers["Cross-Origin-Resource-Policy"] == "same-origin"
            assert res.headers["Cache-Control"] == "no-store"
            if not item["image"]:
                name = unquote(res.headers["Content-Disposition"])
                assert name.startswith("attachment;") and name.endswith(file["name"])


def test_mail_file_access_is_scoped(mail_web, con):
    base, app = mail_web
    for suffix in ("2", "3", "-1", "0?x", "1000000", "%2e%2e", "0/../../x"):
        assert call(base, URL + suffix)[0] == 404
    assert call(base, URL + "0", origin="https://example.test")[0] == 403
    req = urllib.request.Request(base + URL + "0", headers={"Sec-Fetch-Site": "cross-site"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert exc.value.code == 403
    app.conns = {}
    assert call(base, URL + "0")[0] == 404
    app.conns = {"mail": object()}
    con.execute("update messages set source='wecom' where key=?", (KEY,))
    con.commit()
    assert call(base, URL + "0")[0] == 404


def test_mail_files_in_chrome(mail_web, browser_page):  # noqa: F811
    base, _ = mail_web
    page = browser_page
    page.set_viewport_size({"width": 1200, "height": 820})
    page.goto(base)
    context = page.locator("#detail-context")
    context.get_by_text("请看截图").wait_for()
    page.wait_for_function("document.querySelector('#detail-context .mail-file img')?.naturalWidth === 1")
    context.get_by_text("包.zip（不支持）").wait_for()
    with page.expect_download() as download:
        context.get_by_role("link", name="下载 报价138****5678.pdf").click()
    assert download.value.path().read_bytes() == PDF
