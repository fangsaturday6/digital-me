import base64
import io
import json
import time
import zipfile

from core import codex, pipeline, sort, talk
from tests.test_mail import NOW, conn_with, eml, rows, sorted_by_run
from tests.test_mail import mcfg as _mail_cfg
from tests.test_media import PNG, xlsx_bytes

mcfg = _mail_cfg


def sheet():
    data = io.BytesIO(xlsx_bytes([["报价", 15]]))
    with zipfile.ZipFile(data, "a") as z:
        z.writestr("xl/media/image1.png", PNG + b"inside")
        z.writestr("xl/media/../../outside.png", PNG)
    return data.getvalue()


def test_mail_to_both_agents(mcfg, con, tmp_path):
    now = int(time.time())
    m = eml()
    m.add_alternative('<img src="cid:one"><img src="https://example.com/tracker">', subtype="html")
    m.get_payload()[-1].add_related(PNG, maintype="image", subtype="png", cid="<one>")
    for raw in [sheet(), xlsx_bytes([["另一份", 20]])]:
        m.add_attachment(raw, maintype="application", subtype="octet-stream", filename="../../报价.xlsx")
    c = conn_with(mcfg, [(1, now - 10, m)])
    pipeline.run_pull(mcfg, {"mail": c}, {}, None, lambda *_: None, now=now)
    assert len(rows(con)) == 1
    _, x = sorted_by_run(mcfg, con, c, now)
    it = con.execute("select * from items where kind='todo'").fetchone()
    for d, obj, build in [(tmp_path / "sort", x, sort.build_prompt), (tmp_path / "talk", it, talk.build_prompt)]:
        prompt = build(con, mcfg, obj, d)
        assert "请确认报价" in prompt and "来信文件/" in prompt and "来信图片/" in prompt
        assert "Read" in prompt and "../" not in prompt
        assert len(list(d.rglob("*.xlsx"))) == 2
        assert {p.read_bytes() for p in d.rglob("*.png")} == {PNG, PNG + b"inside"}
        assert len(list(d.rglob("*.png"))) == 2
        for p in d.rglob("*"):
            if p.is_file():
                assert p.relative_to(d).as_posix() in prompt
        texts = "".join(p.read_text() for p in d.rglob("*.txt"))
        assert "报价\t15" in texts and "另一份\t20" in texts
        pic = next(d.rglob("*.png"))
        assert codex._read(d, {"file_path": str(pic)})[0]["type"] == "inputImage"
        assert build(con, mcfg, obj, d) == prompt


def test_inline_data_and_invalid_files(mcfg, con, tmp_path):
    m = eml()
    m.add_alternative(f'<img src="data:image/png;base64,{base64.b64encode(PNG).decode()}">'
                      '<img src="https://example.com/tracker">', subtype="html")
    m.add_attachment(b"broken", maintype="application", subtype="pdf", filename="a.pdf")
    m.add_attachment(b"MZ", maintype="application", subtype="octet-stream", filename="a.exe")
    c = conn_with(mcfg, [(1, NOW, m)])
    assert not c.pull(con, NOW, print)
    work = tmp_path / "w"
    text = talk._lines(mcfg, rows(con), work)[0]
    assert "来信图片/" in text and "未读取" in text
    assert [p.read_bytes() for p in work.rglob("*") if p.is_file()] == [PNG]


def test_large_message_and_truncated_message(mcfg, con, monkeypatch, tmp_path):
    from core.connectors import mail
    m = eml()
    payload = b"%PDF-" + b"a" * 2_100_000
    m.add_attachment(payload, maintype="application", subtype="pdf", filename="big.pdf")
    c = conn_with(mcfg, [(1, NOW, m)])
    uid = c.box.uid

    def limited(cmd, *args):
        typ, parts = uid(cmd, *args)
        if cmd == "FETCH":
            limit = int(args[1].split("<0.")[1].split(">")[0])
            meta, raw = parts[0]
            return typ, [(meta, raw[:limit]), b")"]
        return typ, parts

    c.box.uid = limited
    assert not c.pull(con, NOW, print)
    work = tmp_path / "work"
    talk._lines(mcfg, rows(con), work)
    assert next(work.rglob("*.pdf")).read_bytes() == payload
    monkeypatch.setattr(mail, "MAX_BYTES", 2048)
    m.replace_header("Message-ID", "<second@x>")
    c.box.folders["INBOX"].append((2, NOW + 1, m))
    assert not c.pull(con, NOW + 1, print)
    row = rows(con)[1]
    assert "请确认报价" in row["content"]
    assert all("error" in e for e in json.loads(row["mail_files"]))
    assert "未读取" in talk._lines(mcfg, [row], tmp_path / "small")[0]


def test_batch_progress_and_masked_text(mcfg, con, tmp_path, monkeypatch):
    from core.connectors import mail
    monkeypatch.setattr(mail, "BATCH_BYTES", 1)
    first = eml()
    first.add_attachment("看这里,13812345678".encode("gb18030"), maintype="text", subtype="csv", filename="名单.csv")
    c = conn_with(mcfg, [(1, NOW, first), (2, NOW + 1, eml(mid="<later@x>"))])
    assert c.pull(con, NOW, print) == [] and len(rows(con)) == 1
    assert c.pull(con, NOW + 1, print) == [] and len(rows(con)) == 2
    work = tmp_path / "masked"
    talk._lines(mcfg, rows(con), work)
    assert next(work.rglob("*.csv")).read_text() == "看这里,138****5678"


def test_damaged_mime(mcfg, con):
    m = eml()
    m.add_attachment(PNG, maintype="image", subtype="png", filename="图.png")
    raw = m.as_bytes().rsplit(b"\n--", 1)[0]
    c = conn_with(mcfg, [(1, NOW, raw)])
    assert not c.pull(con, NOW, print)
    assert "error" in json.loads(rows(con)[0]["mail_files"])[0]


def test_resume_old_mail(mcfg, con, tmp_path):
    m = eml()
    m.add_attachment(PNG, maintype="image", subtype="png", filename="原图.png")
    now = int(time.time())
    c = conn_with(mcfg, [(1, now - 1, m)])
    pipeline.run_pull(mcfg, {"mail": c}, {}, None, lambda *_: None, now=now)
    sorted_by_run(mcfg, con, c, now)
    it = con.execute("select * from items where kind='todo'").fetchone()
    tid = con.execute("insert into talks(item_id, session, seen) values(?, 'old', ?)",
                      (it["id"], talk.max_seen(con, it["conv"]))).lastrowid
    t = con.execute("select * from talks where id=?", (tid,)).fetchone()
    work = tmp_path / "resume"
    mgr = talk.Manager(mcfg, {"mail": c})
    prompt = mgr._prompt(con, t, it, [{"kind": "say", "text": "再看一下截图"}], work)
    assert "来信图片/" in prompt and "原图.png" in prompt
    assert next(work.rglob("*.png")).read_bytes() == PNG
    assert "来信图片/" not in mgr._prompt(con, t, it, [{"kind": "say", "text": "好的"}], work)


def test_lookup_only_stages_current_thread(mcfg, con):
    import asyncio

    from core import tools

    now = int(time.time())
    m = eml()
    m.add_attachment(PNG, maintype="image", subtype="png", filename="附件.png")
    c = conn_with(mcfg, [(1, now - 1, m)])
    pipeline.run_pull(mcfg, {"mail": c}, {}, None, lambda *_: None, now=now)
    sorted_by_run(mcfg, con, c, now)
    it = con.execute("select * from items where kind='todo'").fetchone()
    m.replace_header("Message-ID", "<second@x>")
    m.replace_header("Subject", "另一个报价")
    c.box.folders["INBOX"].append((2, now, m))
    assert not c.pull(con, now, print)
    _, handlers = tools.build(talk.Manager(mcfg, {"mail": c}), 8, it["id"])
    result = asyncio.run(handlers[tools.name("search_history")]({"keyword": "报价"}))
    text = result["content"][0]["text"]
    assert "另一个报价" in text and text.count("来信图片/") == 1
    assert len(list(talk.talk_dir(mcfg, 8).rglob("*.png"))) == 1
