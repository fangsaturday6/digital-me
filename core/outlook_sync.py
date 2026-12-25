"""用 Microsoft Graph 只读收件箱和已发送。按账号、文件夹独立保存进度。"""
import hashlib
import json
import re
from datetime import UTC, datetime
from email.errors import MessageError
from email.message import EmailMessage
from email.utils import formataddr
from urllib.parse import quote, urlencode, urlsplit

from . import outlook_auth, store

PAGE_LIMIT = 5
FIRST_WINDOW = 3 * 86400
OVERLAP = 600  # 给 Graph 留出索引延迟，同一封信按 Message-ID 去重
FIELDS = ("id,internetMessageId,internetMessageHeaders,subject,from,toRecipients,ccRecipients,"
          "receivedDateTime,sentDateTime,body,hasAttachments")
HEADERS = {"references", "in-reply-to", "auto-submitted", "list-unsubscribe", "precedence"}
CODES = re.compile(r"验证码|驗證碼|验证代码|安全代码|动态口令|一次性密码|\b(?:otp|passcode)\b|"
                   r"\b(?:verification|security|login|sign[- ]?in|one[- ]time) (?:code|password)\b", re.IGNORECASE)


def _iso(at):
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _query(folder, start, until):
    field = "receivedDateTime" if folder == "inbox" else "sentDateTime"
    params = {"$select": FIELDS, "$top": 20, "$orderby": f"{field} asc",
              "$filter": f"{field} ge {_iso(start)} and {field} lt {_iso(until)}"}
    return f"/me/mailFolders/{folder}/messages?" + urlencode(params, safe="$,:", quote_via=quote)


def _page(link, folder):
    # 把 nextLink 原样传回 Graph，绝不把令牌带往其他地址。库中续传的链接也重新检查。
    url = urlsplit(link)
    path = f"/v1.0/me/mailFolders/{folder}/messages"
    if (url.scheme != "https" or url.netloc != "graph.microsoft.com" or url.fragment or not url.query
            or url.path.lower() != path.lower() or re.search(r"[\s\\]", link)):
        raise ValueError("无效的分页链接")
    return link.removeprefix("https://graph.microsoft.com/v1.0")


def _address(obj):
    a = obj["emailAddress"]
    address = a["address"].strip()
    if not re.fullmatch(r'[^\s@,;:<>"()]+@[^\s@,;:<>"()]+', address):
        raise ValueError("邮件地址格式不对")
    return formataddr((" ".join((a.get("name") or "").split()), address))


def _message(data):
    msg = EmailMessage()
    msg["From"] = _address(data["from"])
    for field, header in (("toRecipients", "To"), ("ccRecipients", "Cc")):
        recipients = data.get(field) or []
        if recipients:
            msg[header] = ", ".join(_address(r) for r in recipients[:100])
    msg["Subject"] = " ".join((data.get("subject") or "").split())
    mid = (data.get("internetMessageId") or "").strip()
    if not re.fullmatch(r"<[^\s<>]+>", mid):
        mid = "<" + hashlib.sha256(data["id"].encode()).hexdigest() + "@none>"
    msg["Message-ID"] = mid
    for h in data.get("internetMessageHeaders") or []:
        key = h["name"].lower()
        if key in HEADERS and key not in msg:
            msg[key] = " ".join(h["value"].split())
    body = data.get("body") or {}
    msg.set_content((body.get("content") or "")[:2_000_000],
                    subtype="html" if (body.get("contentType") or "").lower() == "html" else "plain")
    if data.get("hasAttachments"):
        msg.add_attachment(b"", maintype="application", subtype="octet-stream", filename="请在 Outlook 查看")
    return msg


def _parse(data, mine, address, start, until):
    from .connectors.mail import body_text, is_robot

    at = int(datetime.fromisoformat(data["sentDateTime" if mine else "receivedDateTime"]).timestamp())
    if not start <= at < until:
        return None
    if not mine and data["from"]["emailAddress"]["address"].lower().strip() == address:
        return None
    msg = _message(data)
    if (not mine and is_robot(msg)) or CODES.search(str(msg["Subject"]) + "\n" + body_text(msg)):
        return None
    return at, mine, msg


def _fetch(cfg, address, folder, cursor):
    start, until, link = cursor
    path = _page(link, folder) if link else _query(folder, start, until)
    rows = []
    for _ in range(PAGE_LIMIT):
        page = outlook_auth.graph(cfg, address, path)
        if not isinstance(page, dict) or not isinstance(page.get("value"), list):
            raise TypeError("邮件列表格式不对")
        rows.extend(page["value"])
        link = page.get("@odata.nextLink")
        if not link:
            return rows, [max(start, until - OVERLAP), 0, ""]
        path = _page(link, folder)
    return rows, [start, until, link]


def _folder(cfg, con, address, folder, now):
    key = "outlook:cursor:" + hashlib.sha256(address.encode()).hexdigest() + ":" + folder
    saved = store.meta_get(con, key)
    start, stop, link = json.loads(saved) if saved else (now - FIRST_WINDOW, 0, "")
    until = stop or now + 1
    try:
        rows, cursor = _fetch(cfg, address, folder, (start, until, link))
    except (outlook_auth.OutlookError, ValueError, TypeError):
        # 分页链接可能失效，下一轮从该窗口起点重试，已入库的信会去重。
        with con:
            store.meta_set(con, key, json.dumps([start, 0, ""]))
        raise
    parsed, invalid = [], 0
    for row in rows:
        try:
            entry = _parse(row, folder == "sentitems", address, start, until)
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError, IndexError, MessageError):
            invalid += 1
            continue  # 单封异常不阻塞后续邮件，不把信头或正文写入日志
        if entry:
            parsed.append(entry)
    return parsed, (key, json.dumps(cursor)), invalid


def _active(cfg):
    s = outlook_auth.status(cfg)
    return s["address"].strip().lower() if s["enabled"] and s["connected"] else ""


def pull(mail, con, now, log):
    """合并两边的时间线后写入，网络请求期间不占用数据库写锁。"""
    address = _active(mail.cfg)
    if not address:
        return []
    if outlook_auth.status(mail.cfg).get("mode") == "browser":
        from . import outlook_browser
        result = outlook_browser.sync(mail.cfg, con, now)
        if not result["ok"]:
            return ["Outlook：" + result["error"]]
        if result.get("warning"):
            return ["Outlook：" + result["warning"]]
        log(f"Outlook 网页：收件箱 {result['received']}，已发送 {result['sent']}，新增 {result['added']}")
        return []
    messages, cursors, errors, invalid = [], [], [], 0
    for folder in ("inbox", "sentitems"):
        try:
            batch, cursor, bad = _folder(mail.cfg, con, address, folder, int(now))
        except outlook_auth.OutlookError as e:
            errors.append(f"Outlook：{e}")
        except (ValueError, TypeError):
            errors.append("Outlook：邮件列表异常，下一轮重试")
        else:
            messages.extend(batch)
            cursors.append(cursor)
            invalid += bad
    if _active(mail.cfg) != address:
        return []
    count = 0
    with con:
        for at, mine, msg in sorted(messages, key=lambda entry: entry[0]):
            row = mail.to_message(con, msg, at, mine, address, outlook=True)
            count += store.insert_message(con, row)
        for key, cursor in cursors:
            store.meta_set(con, key, cursor)
    log(f"Outlook：新 {count} 封，格式异常 {invalid} 封，{len(errors)} 个文件夹未同步")
    return list(dict.fromkeys(errors))
