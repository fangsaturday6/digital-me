import json
from email.utils import formatdate

import pytest

from core import mail_files, talk
from core import outlook_browser as ow
from core import outlook_chrome as chrome
from tests import test_mail
from tests import test_outlook_browser as browser
from tests.test_media import PNG
from tests.test_web import call

mcfg = browser.mcfg
session = browser.session
BASE, ME, NOW = browser.BASE, browser.ME, browser.NOW
ROW = dict(browser.ROW, folder="focus")


def letter(body="全文\n" + "x" * 6700 + "末尾", sender=ROW["email"]):
    m = test_mail.eml(frm=sender, to=ME, subject=ROW["subject"], body=body, Date=formatdate(ROW["at"]))
    m.add_attachment(PNG, maintype="image", subtype="png", filename="截图.png")
    return m.as_bytes()


def downloads(monkeypatch, values):
    run, calls = chrome.run, []

    def mock(fn, mode, address, arg, *args, url=""):
        if mode != "download":
            return run(fn, mode, address, arg, *args, url=url)
        assert url == ow.HOME and address == ME
        calls.append(arg["id"])
        result = values.pop(0)
        if isinstance(result, bytes):
            return {"address": ME, "raw": result}
        return result
    monkeypatch.setattr(chrome, "run", mock)
    return calls


def test_upgrade_idempotent(session, con, monkeypatch, mcfg, tmp_path):
    base, state, _ = session
    assert call(base, BASE+"/browser", {})[1]["added"] == 1
    old = dict(con.execute("select rowid,* from messages").fetchone())
    state["inbox"] = [ROW]
    calls = downloads(monkeypatch, [letter()])
    assert call(base, BASE+"/sync", {})[1]["full"] == 1
    assert call(base, BASE+"/sync", {})[1]["added"] == 0
    assert calls == [ROW["id"]]
    row = con.execute("select rowid,* from messages").fetchone()
    assert all(old[k] == row[k] for k in ("rowid","conv","key","processed"))
    assert "末尾" in row["content"] and "摘要" not in row["content"]
    assert con.execute("select count(*) from events where kind='msg'").fetchone()[0] == 1
    assert "来信图片/" in talk._lines(mcfg, [row], tmp_path)[0]
    data = call(base, BASE)[1]
    assert data["preview"][0]["full"] and data["preview"][0]["key"] == row["key"]
    assert "末尾" not in json.dumps(data, ensure_ascii=False)


def test_download_failure_retry_and_clock(session, con, monkeypatch):
    base, state, _ = session
    state["inbox"] = [dict(ROW, at=ROW["at"] + 8 * 3600)]
    downloads(monkeypatch, [{"error":"download"}, letter()])
    assert call(base, BASE+"/browser", {})[1]["warning"]
    assert call(base, BASE+"/sync", {})[1]["full"] == 1
    row, = test_mail.rows(con)
    assert abs(row["msg_time"] - ROW["at"]) < 60
    assert "末尾" in row["content"]


def test_mismatch_falls_back_and_sensitive_skipped(session, con, monkeypatch, mcfg):
    base, state, _ = session
    state["inbox"] = [ROW, dict(ROW,id="second")]
    downloads(monkeypatch, [letter("验证码 345678"), letter(sender="wrong@example.org")])
    result = call(base, BASE+"/browser", {})[1]
    assert result["added"] == 0 and "摘要" in result["warning"]
    assert not test_mail.rows(con)
    assert not con.execute("select * from events where kind='msg'").fetchall()
    entry, = call(base, BASE)[1]["preview"]
    assert not entry["full"] and "key" not in entry
    assert not (mcfg.data_dir/"media"/"mail").exists()


def test_account_switch_discards_batch(session, con, monkeypatch, mcfg):
    base, state, _ = session
    state["inbox"] = [ROW,dict(ROW,id="second")]
    downloads(monkeypatch, [letter(), {"error":"account"}])
    assert call(base, BASE+"/browser", {})[0] == 400
    assert not test_mail.rows(con)
    assert not (mcfg.data_dir/"media"/"mail").exists()


def test_dom_uses_eml_instead_of_opening(browser_page):
    page = browser_page
    page.route("**/*", lambda route: route.fulfill(body="""<!doctype html>
    <div role="treeitem" aria-level="1" title="person@outlook.test">Account</div>
    <div role="treeitem" aria-selected="true" title="Inbox - 1 item">Inbox</div>
    <div role="listbox"><div role="option" data-convid="one" aria-label="Unread A" onclick="throw Error()"
     oncontextmenu="event.preventDefault();document.querySelector('button').hidden=false">
      <span class="v" title="other@test.example">Other</span><span class="v">Invoice</span>
      <span class="v" title="Thu 12/24/2026 6:55 AM">6:55</span><span class="v">Body</span>
    </div></div><button hidden role="menuitem" onclick="const a=document.createElement('a');
    a.download='attachment.eml';a.href=window.URL.createObjectURL(new Blob(['EML']));document.body.append(a);a.click()">Download</button>
    """,content_type="text/html"))
    page.goto(ow.HOME)
    reader = ow.READER.read_text()
    row = page.evaluate(reader, "inbox")["rows"][0]
    assert row["folder"] == "inbox"
    go = f"arg=>({reader})('download','{ME}',arg)"
    assert page.evaluate(go, dict(row, subject="wrong"))["error"]
    assert page.evaluate(go, row)["size"] == 3
    assert page.evaluate("()=>globalThis.__meEml.text()") == "EML"
    assert page.locator('[role=option]').get_attribute("aria-label") == "Unread A"


@pytest.fixture
def browser_page():
    sync = pytest.importorskip("playwright.sync_api")
    with sync.sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome")
        yield b.new_page()
        b.close()


def test_order_number_and_restoring_deleted_file(session, con, monkeypatch, mcfg):
    base, state, _ = session
    state["inbox"] = [dict(ROW, preview="订单号 12345678"), dict(ROW, id="otp", preview="123456")]
    calls = downloads(monkeypatch, [letter("订单号 12345678"), letter("订单号 12345678")])
    assert call(base, BASE+"/browser", {})[1]["full"] == 1
    row, = test_mail.rows(con)
    path = mail_files.path(mcfg, mail_files.entries(row)[0])
    path.unlink()
    assert call(base, BASE+"/sync", {})[1]["added"] == 0
    assert path.read_bytes() == PNG and len(calls) == 2


def test_failed_rows_rotate_without_early_processing(session, con, monkeypatch):
    base, state, _ = session
    state["inbox"] = [dict(ROW, id=str(i), at=ROW["at"]-i) for i in range(7)]
    calls = downloads(monkeypatch, [{"error":"download"}]*5 + [letter()] + [{"error":"download"}]*4)
    assert call(base, BASE+"/browser", {})[1]["added"] == 0
    assert not test_mail.rows(con)
    assert call(base, BASE+"/sync", {})[1]["added"] == 1
    assert calls == list("0123456012")
    assert "retry" not in call(base, BASE)[1]
    assert len(test_mail.rows(con)) == 1


def test_mailbox_clock_rejects_different_message(session, con, monkeypatch, mcfg):
    base, state, _ = session
    mcfg.extra = {**mcfg.extra, "outlook":{"web_utc_offset_minutes":0}}
    state["inbox"] = [dict(ROW, at=ROW["at"]-2700)]
    downloads(monkeypatch, [letter()])
    assert call(base, BASE+"/browser", {})[1]["added"] == 0
    assert not test_mail.rows(con)


def test_temporary_tab_from_download_to_work_folder(browser_page, mcfg, tmp_path):
    import base64

    from core import outlook_eml
    from tests.test_media import xlsx_bytes

    page = browser_page
    downloads_seen = []
    page.on("download", downloads_seen.append)
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="""<!doctype html>
    <div role="treeitem" aria-level="1" title="person@outlook.test">Account</div>
    <div role="treeitem" aria-selected="true" title="Inbox - 1 item">Inbox</div>
    <div role="listbox"><div role="option" data-convid="one" aria-label="Unread A"
     oncontextmenu="event.preventDefault();document.querySelector('button').hidden=false">
      <span class="v" title="other@test.example">Other</span><span class="v">Invoice</span>
      <span class="v" title="Thu 12/24/2026 6:55 AM">6:55</span><span class="v">Body</span>
    </div></div><button hidden role="menuitem" onclick="downloadLetter()">Download</button>
    <script>
    let clicks = 0;
    function downloadLetter(){
      clicks++;
      setTimeout(()=>{
        const a=document.createElement('a');
        a.download='letter.eml';
        a.href=URL.createObjectURL(new Blob([Uint8Array.from(atob(window.payload), x=>x.charCodeAt(0))]));
        document.body.append(a); a.click();
      },850);
    }
    </script>"""))
    page.goto(ow.HOME)
    session = page.context.new_cdp_session(page)

    class Tab:
        def call(self, method, session="", **params):
            return client.send(method, params)

    client = session
    reader = ow.READER.read_text()
    raw, = chrome._evaluate(Tab(), "", reader, ["inbox", ME, "", 0], True)["rows"]
    msg = test_mail.eml(frm=raw["email"], to=ME, subject="Invoice", Date=formatdate(raw["at"]))
    msg.add_alternative('<p>Body 末尾</p><img src="cid:pic">', subtype="html")
    msg.get_payload()[1].add_related(PNG, maintype="image", subtype="png", cid="<pic>")
    msg.add_attachment(xlsx_bytes([["订单", 12345678]]), maintype="application", subtype="octet-stream", filename="清单.xlsx")
    msg.add_attachment(b"A"*600000, maintype="text", subtype="plain", filename="notes.txt")
    data = msg.as_bytes()
    page.evaluate("x=>{window.payload=x}", base64.b64encode(data).decode())
    result = chrome._evaluate(Tab(), "", reader, ["download", ME, raw, 0], True)
    assert page.evaluate("clicks") == 1 and not downloads_seen
    assert len(data) > 750_000 and result["raw"] == data
    row, _, _ = ow._message(mcfg, raw, ME, False, raw["at"])
    full = outlook_eml.materialize(mcfg, row, outlook_eml.parse(result["raw"], row, ME, known_zone=True))
    work = tmp_path / "job"
    text = talk._lines(mcfg, [full], work)[0]
    assert "末尾" in text and "来信图片/" in text and "清单.xlsx" in text
    assert next(work.glob("来信图片/*.png")).read_bytes() == PNG
    assert "订单" in next(work.glob("来信文件/*.xlsx.txt")).read_text()
