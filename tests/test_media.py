import hashlib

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
    assert media.media_url('{"url": "%sa.png"}' % PREFIX) == PREFIX + "a.png"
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
