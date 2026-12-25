import hashlib
import io
import zipfile

import pytest

from core import media

PREFIX = "https://www.example.com/static-cf/qywechat/conversation_chat/"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
JPG = b"\xff\xd8\xff\xe0" + b"0" * 20
GIF = b"GIF89a" + b"0" * 20
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"0" * 20


@pytest.fixture
def mcfg(cfg):
    cfg.wecom["media_prefix"] = PREFIX
    return cfg


def fake_http(body, seen=None):
    def h(url, **kw):
        if seen is not None:
            seen.append(url)
        if isinstance(body, Exception):
            raise body
        return body
    return h


def name_of(url, ext):
    return hashlib.sha1(url.encode()).hexdigest()[:16] + "." + ext


@pytest.mark.parametrize("data,ext", [(PNG, "png"), (JPG, "jpg"), (GIF, "gif"), (WEBP, "webp")])
def test_fetch_image_detects_type_by_magic(mcfg, data, ext):
    url = PREFIX + "a/b/xxx"            # URL 里没有扩展名也行
    p = media.fetch_image(mcfg, url, http=fake_http(data))
    assert p == mcfg.data_dir / "media" / name_of(url, ext)
    assert p.read_bytes() == data


def test_fetch_image_rejects_other_hosts_and_schemes(mcfg):
    seen = []
    for u in ["https://evil.example/static-cf/qywechat/conversation_chat/a.png",
              "http://www.example.com/static-cf/qywechat/conversation_chat/a.png",
              "https://www.example.com/static-cf/qywechat/other/a.png",
              PREFIX.replace("https://www.example.com", "https://www.example.com.evil.com") + "a.png",
              "file:///etc/passwd", "", None]:
        assert media.fetch_image(mcfg, u, http=fake_http(PNG, seen)) is None
    assert seen == []                    # 一次都没去下载


def test_fetch_image_needs_media_prefix(cfg):
    seen = []
    assert media.fetch_image(cfg, PREFIX + "a.png", http=fake_http(PNG, seen)) is None
    assert seen == []


def test_fetch_image_https_only_even_if_prefix_misconfigured(mcfg):
    mcfg.wecom["media_prefix"] = "http://www.example.com/x/"
    assert media.fetch_image(mcfg, "http://www.example.com/x/a.png", http=fake_http(PNG)) is None


def test_fetch_image_discards_non_images(mcfg):
    for body in (b"<html>nope</html>", b"%PDF-1.4 ...", b"", b"RIFF\x10\x00\x00\x00WAVEfmt "):
        assert media.fetch_image(mcfg, PREFIX + "a.pdf", http=fake_http(body)) is None
    assert not (mcfg.data_dir / "media").exists() or list((mcfg.data_dir / "media").iterdir()) == []


def test_fetch_image_dedupes(mcfg):
    seen = []
    url = PREFIX + "x.png"
    p1 = media.fetch_image(mcfg, url, http=fake_http(PNG, seen))
    p2 = media.fetch_image(mcfg, url, http=fake_http(PNG, seen))
    assert p1 == p2 and len(seen) == 1


def test_fetch_image_failure_returns_none(mcfg):
    assert media.fetch_image(mcfg, PREFIX + "x.png", http=fake_http(OSError("断网"))) is None
    assert media.fetch_image(mcfg, PREFIX + "x.png", http=fake_http(ValueError("超过上限"))) is None


def test_fetch_image_default_uses_http_bytes(mcfg, monkeypatch):
    calls = []
    monkeypatch.setattr(media, "http_bytes", lambda url, **kw: calls.append(url) or PNG)
    assert media.fetch_image(mcfg, PREFIX + "z.png") is not None and calls == [PREFIX + "z.png"]


def test_media_url_and_file_name():
    assert media.media_url(PREFIX + "a.png") == PREFIX + "a.png"
    assert media.media_url(f'{{"url": "{PREFIX}a.png"}}') == PREFIX + "a.png"
    assert media.media_url("没有地址") is None
    assert media.file_name(PREFIX + "d/%E6%8A%A5%E4%BB%B7%E5%8D%95.xlsx?x=1") == "报价单.xlsx"
    assert media.file_name("乱七八糟") == "乱七八糟"


def test_default_download_passes_allow_check(mcfg, monkeypatch):
    seen = {}

    def fake(url, **kw):
        seen["allow"] = kw.get("allow")
        return PNG

    monkeypatch.setattr(media, "http_bytes", fake)
    media.fetch_image(mcfg, PREFIX + "r.png")
    assert seen["allow"](PREFIX + "other.png") and not seen["allow"]("https://evil.example/x.png")


# ---------- 来信文件（Excel、Word、PDF 这类） ----------
def xlsx_bytes(rows, sheet="权限"):
    """最小的 xlsx：一张表，字符串走共享字符串，数字直接写。"""
    strings, cells = [], []
    for r, row in enumerate(rows, 1):
        cs = []
        for c, v in enumerate(row):
            ref = f"{chr(65 + c)}{r}"
            if isinstance(v, str):
                strings.append(v)
                cs.append(f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>')
            else:
                cs.append(f'<c r="{ref}"><v>{v}</v></c>')
        cells.append(f'<row r="{r}">{"".join(cs)}</row>')
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} {rel}><sheets><sheet name="{sheet}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml" '
                   'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"/></Relationships>')
        z.writestr("xl/sharedStrings.xml", f'<sst {ns}>' + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet {ns}><sheetData>{"".join(cells)}</sheetData></worksheet>')
    return b.getvalue()


def docx_bytes(paras):
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml", f"<w:document {w}><w:body>"
                   + "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paras) + "</w:body></w:document>")
    return b.getvalue()


XLSX_URL = PREFIX + "20261216/file/1_ab/%E6%9D%83%E9%99%90%E7%A1%AE%E8%AE%A4.xlsx"


def test_fetch_file_keeps_office_files_by_extension_and_magic(mcfg):
    data = xlsx_bytes([["菜单", "能看"], ["采购订单", 1]])
    p = media.fetch_file(mcfg, XLSX_URL, http=fake_http(data))
    assert p == mcfg.data_dir / "media" / name_of(XLSX_URL, "xlsx") and p.read_bytes() == data
    assert media.local_file(mcfg, XLSX_URL) == p
    pdf = PREFIX + "a/%E6%8A%A5%E4%BB%B7.pdf"
    assert media.fetch_file(mcfg, pdf, http=fake_http(b"%PDF-1.7 ...")).suffix == ".pdf"


def test_fetch_file_rejects_wrong_magic_unknown_type_and_other_hosts(mcfg):
    seen = []
    assert media.fetch_file(mcfg, XLSX_URL, http=fake_http("<html>登录</html>".encode())) is None        # 扩展名对、内容不对
    assert media.fetch_file(mcfg, PREFIX + "a/run.exe", http=fake_http(b"MZ..", seen)) is None    # 不收的类型：不下载
    assert media.fetch_file(mcfg, "https://evil.example/a.xlsx", http=fake_http(b"PK\x03\x04", seen)) is None
    assert media.fetch_file(mcfg, XLSX_URL, http=fake_http(OSError("断网"))) is None
    assert seen == [] and media.local_file(mcfg, XLSX_URL) is None


def test_to_text_reads_xlsx_and_docx(tmp_path):
    x = tmp_path / "a.xlsx"
    x.write_bytes(xlsx_bytes([["菜单", "能看"], ["采购订单", 1], ["", "备注"]]))
    t = media.to_text(x)
    assert "## 工作表：权限" in t and "菜单\t能看" in t and "采购订单\t1" in t and "\t备注" in t
    d = tmp_path / "b.docx"
    d.write_bytes(docx_bytes(["第一段", "第二段"]))
    assert media.to_text(d) == "第一段\n第二段"
    bad = tmp_path / "c.xlsx"
    bad.write_bytes(b"PK\x03\x04" + "坏的".encode())
    assert media.to_text(bad) is None
    assert media.to_text(tmp_path / "d.pdf") is None


def _sheet(tmp_path, xml, repeat=False):
    path = tmp_path / "table.xlsx"
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes([["原文"]]))) as old, zipfile.ZipFile(path, "w") as new:
        for name in old.namelist():
            data = old.read(name)
            if name.endswith("/sheet1.xml"):
                data = ("<sheetData>" + xml + "</sheetData>").encode()
            if name == "xl/workbook.xml" and repeat:
                data = data.replace(b"</sheets>", b'<sheet name="copy" r:id="rId1"/></sheets>')
            new.writestr(name, data)
    return path


def test_xlsx_limits_columns_and_repeated_sheets(tmp_path, monkeypatch):
    x = _sheet(tmp_path, '<row><c r="XFE1"><v>42</v></c></row>')
    assert media.to_text(x) is None
    x = _sheet(tmp_path, '<row><c r="A1" t="s"><v>0</v></c></row>', repeat=True)
    assert media.to_text(x).count("原文") == 1
    monkeypatch.setattr(media, "MAX_TEXT", 6)
    assert media.to_text(x) == "## 工作表\n……（太长，后面截掉了）"


def test_office_limits_unpacked_xml_and_entities(tmp_path, monkeypatch):
    d = tmp_path / "a.docx"
    with zipfile.ZipFile(d, "w") as z:
        z.writestr("word/document.xml", '<!DOCTYPE p [<!ENTITY x "abc">]><p><t>&x;</t></p>')
    assert media.to_text(d) is None
    with zipfile.ZipFile(d, "w") as z:
        z.writestr("word/document.xml", "<p>" + "<r>" * 200 + "<t>x</t>" + "</r>" * 200 + "</p>")
    assert media.to_text(d) is None
    d.write_bytes(docx_bytes(["很长" * 20]))
    monkeypatch.setattr(media, "MAX_XML_TOTAL", 100)
    assert media.to_text(d) is None
    monkeypatch.setattr(media, "MAX_XML_TOTAL", 10000)
    monkeypatch.setattr(media, "MAX_PART", 20)
    assert media.to_text(d) is None


def test_pptx_slide_text(tmp_path):
    p = tmp_path / "报告.pptx"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("ppt/slides/slide10.xml", "<p><t>总结</t></p>")
        z.writestr("ppt/slides/slide2.xml", "<p><t>概</t><t>览</t></p>")
    text = media.to_text(p)
    assert text.index("概览") < text.index("总结")


def test_pdf_text_optional_and_bounded(tmp_path, monkeypatch):
    import shutil

    f = tmp_path / "-a b.pdf"
    f.write_bytes(b"%PDF-1.7")
    tool = tmp_path / "pdftotext"
    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: str(tool))
    assert media.to_text(f) is None
    tool.write_text("#!/bin/sh\nprintf '报价清单'")
    tool.chmod(0o700)
    assert media.to_text(f) == "报价清单"
    tool.write_text("#!/bin/sh\nprintf '  '\n")
    assert media.to_text(f) is None
    tool.write_text("#!/bin/sh\nexit 1\n")
    assert media.to_text(f) is None
    monkeypatch.setattr(media, "MAX_TEXT", 2)
    tool.write_text("#!/bin/sh\nprintf '12345678901234567890'")
    assert media.to_text(f) == "12\n……（太长，后面截掉了）"
    monkeypatch.setattr(media, "PDF_TIMEOUT", 0.1)
    tool.write_text("#!/bin/sh\nexec sleep 2\n")
    assert media.to_text(f) is None
