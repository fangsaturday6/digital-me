"""只处理 Outlook 网页下载的 EML。解析、核对、过滤均不落盘，提交时才存附件。"""
import json
import re
import unicodedata
from datetime import UTC
from email import errors, policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parsedate_to_datetime

from . import mail_files
from .connectors import mail
from .outlook_sync import CODES

MAX_BYTES = mail.MAX_BYTES
MAX_BODY = 200_000
URL = re.compile(r"https?://\S+", re.IGNORECASE)
AUTH = re.compile(
    r"登录|登入|重置密码|临时密码|重設密碼|动态密码|安全码|認證碼|授权码|口令|"
    r"\b(?:sign[ -]?in|log[ -]?in|reset (?:your )?password|temporary password|one[ -]time|"
    r"magic link|access code|authentication code|verify your|confirm your email|your code)\b|"
    r"^[ \t]*\d{6,8}[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)
INVALID = "Outlook 原信不完整或与列表不匹配"


def sensitive(text: str) -> bool:
    """过滤认证信息，不把正文中的普通订单号、金额或日期一律当成验证码。"""
    normalized = unicodedata.normalize("NFKC", text).replace("\u200b", "")
    return bool(CODES.search(normalized) or AUTH.search(normalized))


def _subject(text):
    # 会话列表可能省略 Re:，且列表主题最长 300 字。
    label = URL.sub("[链接]", " ".join(text.split()))[:300]
    value = unicodedata.normalize("NFKC", label).casefold()
    while match := mail.REPLY_RE.match(value):
        value = value[match.end():].lstrip()
    return value


def _timestamp(value):
    try:
        date = parsedate_to_datetime(str(value))
        return (date if date.tzinfo else date.replace(tzinfo=UTC)).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def sent_at(msg: EmailMessage) -> int:
    return int(_timestamp(msg.get("Date")) or 0)


def _matches_time(msg, row, known_zone):
    # Outlook 列表未注明时区，可能和本机相差一天。入站优先取最后一跳的收件时间，容纳运输延迟。
    at = row["msg_time"]
    tolerance = 60 if known_zone else 26 * 3600
    if row["inbound"] and msg.get("Received"):
        delivered = _timestamp(str(msg["Received"]).rpartition(";")[2])
        if delivered is not None:
            return abs(at - delivered) <= tolerance
    sent = sent_at(msg)
    return bool(sent) and abs(at - sent) <= tolerance


def _matches(msg, row, address, known_zone):
    if not row["conv"].startswith(mail.outlook_prefix(address) + "web-"):
        return False
    if any(len(msg.get_all(key, [])) != 1 for key in ("From", "Subject")) or len(msg.get_all("Date", [])) > 1:
        return False
    expected = row["sender_no"] if row["inbound"] else address
    senders = msg["From"].addresses
    if not expected or len(senders) != 1 or senders[0].addr_spec.lower() != expected.strip().lower():
        return False
    subject = _subject(row["content"].partition("\n")[0].removeprefix("主题："))
    return subject and subject == _subject(str(msg["Subject"])) and _matches_time(msg, row, known_zone)


def _check_parts(msg):
    for part in msg.walk():
        if not part.is_multipart() and (part.get("Content-Transfer-Encoding") or "").lower() == "base64":
            part.get_payload(decode=True)  # 解码后邮件库才会记录 Base64 损坏
        if part.defects:
            raise ValueError(INVALID)
        if part.get_content_type() in ("text/plain", "text/html"):
            text = mail._part_text(part)
            if sensitive(mail.html_text(text) if part.get_content_type() == "text/html" else text):
                return False
    return True


def parse(raw: bytes, row: dict, address: str, *, known_zone=False) -> EmailMessage | None:
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BYTES:
        raise ValueError(INVALID)
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        if not _matches(msg, row, address, known_zone):
            raise ValueError(INVALID)
        if sensitive(str(msg["Subject"])) or not _check_parts(msg):
            return None
        return msg
    except (errors.MessageError, LookupError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        raise ValueError(INVALID) from None


def materialize(cfg, row: dict, msg: EmailMessage) -> dict:
    """仅替换展示内容和清单。沿用网页消息编号、会话、已处理状态和原有回复限制。"""
    header = row["content"].partition("\n")[0]
    # 与 Outlook 阅读窗格一致，优先 HTML 正文。部分来信的纯文本版本只有「请用 HTML 查看」。
    html = msg.get_body(preferencelist=("html",))
    visible = mail.body_text(html) if html is not None else ""
    body = URL.sub("[链接]", visible or mail.body_text(msg))
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY] + "\n（正文过长，已截断）"
    files = mail_files.collect(cfg, msg)
    return {**row, "content": f"{header}\n\n{body}", "mail_files": json.dumps(files, ensure_ascii=False)}
