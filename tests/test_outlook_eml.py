"""Outlook 网页下载的原信只能补全同一封可见邮件。"""
import json
from datetime import UTC, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime

import pytest

from core import mail_files, outlook_browser, outlook_eml
from tests.test_media import PNG, xlsx_bytes

ME = "me@outlook.test"
FROM = "sender@shop.test"
NOW = 1_800_000_000


def listing(cfg, sender=FROM, sent=False):
    item = {"id": "conversation", "at": NOW, "subject": "确认 订单", "preview": "您好", "email": sender, "sender": "店铺"}
    row, quiet, _ = outlook_browser._message(cfg, item, ME, sent, NOW)
    return {**row, "processed": int(quiet)}


def letter(body="请看内容", sender=FROM, at=NOW-90, subject="确认 订单", subtype="plain"):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"发件人 <{sender}>"
    msg["To"] = ME
    msg["Date"] = format_datetime(datetime.fromtimestamp(at, UTC).astimezone(timezone(timedelta(hours=8))))
    msg.set_content(body, subtype=subtype)
    return msg


def test_long_html_with_cid_image_and_attachment(cfg):
    row = listing(cfg)
    msg = letter('<p>第一段</p><a href="https://example.org/private">看详情</a><br>'
                 '<img src="cid:one"><img src="https://tracker.example">'
                 '<blockquote>原邮件</blockquote><script>secret</script>' + "字" * 7100 + "末尾",
                 sender=FROM.upper(), subject="Re: 确认   订单", subtype="html")
    msg.add_related(PNG, maintype="image", subtype="png", cid="<one>")
    sheet = xlsx_bytes([["订单", 123456]])
    msg.add_attachment(sheet, maintype="application", subtype="octet-stream", filename="报价.xlsx")
    parsed = outlook_eml.parse(msg.as_bytes(), row, ME)
    assert isinstance(parsed, EmailMessage) and not (cfg.data_dir / "media").exists()
    full = outlook_eml.materialize(cfg, row, parsed)
    assert full["content"].startswith("主题：确认 订单\n\n第一段\n")
    assert "原邮件" in full["content"] and "末尾" in full["content"] and "[链接]" in full["content"]
    assert not any(x in full["content"] for x in ("<img", "secret", "example", "private", "网页摘要"))
    assert {k: v for k, v in full.items() if k not in {"content", "mail_files"}} == {
        k: v for k, v in row.items() if k != "content"}
    assert "mail_files" not in row
    assert {mail_files.path(cfg, e).read_bytes() for e in json.loads(full["mail_files"])} == {PNG, sheet}


def test_plain_preserves_quoted_history_and_order_number(cfg):
    row = listing(cfg)
    msg = letter("订单号 12345678\n第二行 https://example.test/secret\n\n> 上次的回复")
    full = outlook_eml.materialize(cfg, row, outlook_eml.parse(msg.as_bytes(), row, ME))
    assert full["content"] == "主题：确认 订单\n\n订单号 12345678\n第二行 [链接]\n\n> 上次的回复"
    assert full["mail_files"] == "[]"


def test_auto_notification_keeps_content_and_processed(cfg):
    sender = "no-reply@shop.test"
    row = listing(cfg, sender)
    msg = letter("您的订单已发货", sender=sender)
    full = outlook_eml.materialize(cfg, row, outlook_eml.parse(msg.as_bytes(), row, ME))
    assert row["processed"] == full["processed"] == 1 and "已发货" in full["content"]


def test_max_body_length(cfg):
    row = listing(cfg)
    msg = letter("a" * 200_100 + "不展示")
    result = outlook_eml.materialize(cfg, row, outlook_eml.parse(msg.as_bytes(), row, ME))
    assert 200_000 < len(result["content"]) < 200_100 and "截断" in result["content"]


@pytest.mark.parametrize("body", ["末尾验证码 987654", "Your verification code is 123456",
                                  "Click to sign in.", "重置密码", "口令：abc", "Your code: 432198",
                                  "临时密码", "OTP", "123456"])
def test_sensitive_content_skipped_before_saving(cfg, body):
    msg = letter(body)
    msg.add_attachment(PNG, maintype="image", subtype="png", filename="one.png")
    assert outlook_eml.parse(msg.as_bytes(), listing(cfg), ME) is None
    assert not (cfg.data_dir / "media").exists()


def test_code_after_cutoff_or_in_html_alternative(cfg):
    row = listing(cfg)
    assert outlook_eml.parse(letter("x" * 200_100 + "验证码").as_bytes(), row, ME) is None
    msg = letter()
    msg.add_alternative("<div>欢迎</div><p>验证码：123456</p>", subtype="html")
    assert outlook_eml.parse(msg.as_bytes(), row, ME) is None


@pytest.mark.parametrize("changes", [{"sender": "unknown@shop.test"}, {"subject": "别的订单"},
                                     {"at": NOW - 172800}, {"at": NOW + 172800}])
def test_mismatch_rejected(cfg, changes):
    with pytest.raises(ValueError):
        outlook_eml.parse(letter(**changes).as_bytes(), listing(cfg), ME)


def test_sent_requires_own_sender(cfg):
    row = listing(cfg, sent=True)
    assert outlook_eml.parse(letter(sender=ME, at=NOW+22).as_bytes(), row, ME)
    with pytest.raises(ValueError):
        outlook_eml.parse(letter().as_bytes(), row, ME)


def test_transport_delay_and_account_binding(cfg):
    row = listing(cfg)
    msg = letter(at=NOW - 86400)
    msg["Received"] = "from origin by server; " + format_datetime(datetime.fromtimestamp(NOW+33, UTC))
    assert outlook_eml.parse(msg.as_bytes(), row, ME)
    with pytest.raises(ValueError):
        outlook_eml.parse(msg.as_bytes(), row, "another@outlook.test")


def test_invalid_mime_and_size(cfg, monkeypatch):
    row = listing(cfg)
    msg = letter()
    msg.add_attachment(PNG, maintype="image", subtype="png", filename="one.png")
    for raw in (b"", b"bad", msg.as_bytes().rsplit(b"\n--", 1)[0], b"From: other@test.test\n" + msg.as_bytes()):
        with pytest.raises(ValueError):
            outlook_eml.parse(raw, row, ME)
    monkeypatch.setattr(outlook_eml, "MAX_BYTES", 100)
    with pytest.raises(ValueError):
        outlook_eml.parse(msg.as_bytes(), row, ME)



@pytest.mark.parametrize("offset", [-26 * 3600, -28808, 28808, 26 * 3600])
def test_different_browser_and_outlook_timezones(cfg, offset):
    row = listing(cfg)
    msg = letter(at=NOW + offset)
    parsed = outlook_eml.parse(msg.as_bytes(), row, ME)
    assert outlook_eml.sent_at(parsed) == NOW + offset
    assert outlook_eml.sent_at(EmailMessage()) == 0


def test_full_html_alternate_and_text_only_fallback(cfg):
    row = listing(cfg)
    msg = letter("Please view in HTML")
    msg.add_alternative("<p>订单已发货</p><p>这是最后一段</p>", subtype="html")
    full = outlook_eml.materialize(cfg, row, outlook_eml.parse(msg.as_bytes(), row, ME))
    assert "这是最后一段" in full["content"]
    other = letter("正文保留")
    other.add_alternative('<img src="https://tracker.example/">', subtype="html")
    fallback = outlook_eml.materialize(cfg, row, outlook_eml.parse(other.as_bytes(), row, ME))
    assert "正文保留" in fallback["content"]


def test_multiline_code_and_corrupt_base64(cfg):
    row = listing(cfg)
    msg = letter("Hello\n123456\nWorld")
    raw = msg.as_bytes().replace(b"\n", b"\r\n")
    assert outlook_eml.parse(raw, row, ME) is None
    invalid = letter()
    invalid.add_attachment(b"1234", maintype="image", subtype="png", filename="one.png")
    with pytest.raises(ValueError):
        outlook_eml.parse(invalid.as_bytes().replace(b"MTIzNA==", b"**broken"), row, ME)
