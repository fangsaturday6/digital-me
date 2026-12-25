"""日常 Chrome 的个人 Outlook。按可见会话从后台标签下载原信，浏览器认证材料始终留在 Chrome。"""
import hashlib
import json
import os
import re
import time
from pathlib import Path

from . import (
    inbox,
    mail_files,
    mail_settings,
    outlook_eml,
    pipeline,
    settings,
    sort,
    store,
)
from . import outlook_auth as auth
from . import outlook_chrome as chrome
from .connectors.mail import ROBOT_RE, is_robot, outlook_prefix
from .outlook_sync import CODES, FIRST_WINDOW

READER = Path(__file__).parent / "webui" / "outlook_reader.js"
HOME = "https://outlook.live.com/mail/"
SENSITIVE = re.compile(r"登录|登入|重置密码|临时密码|重設密碼|动态密码|登录码|安全码|認證碼|授权码|"
                       r"\b(?:sign[ -]?in|log[ -]?in|reset (?:your )?password|temporary password|"
                       r"one[ -]time|magic link|access code|authentication code|verify your|confirm your email)\b|"
                       r"\b\d{6,8}\b", re.IGNORECASE)
WRONG = "网页中的 Outlook 账号与绑定账号不同，请切回原账号"
INVALID = "无法识别 Outlook 邮件列表，请在 Chrome 中打开收件箱后重试"


def view(cfg, con):
    state = auth.status(cfg)
    if state["mode"] != "browser" or not state["connected"]:
        return state
    key = "outlook:web:" + outlook_prefix(state["address"])
    stats = json.loads(store.meta_get(con, key, "{}"))
    return {**{k: v for k, v in stats.items() if k not in ("filtered", "retry")}, **state}


def _read(mode, address="", category="", *, offset=None):
    try:
        reader = READER.read_text(encoding="utf-8")
    except OSError:
        raise chrome.ChromeError("无法加载 Outlook 网页读取程序") from None
    result = chrome.run(reader, mode, address, category, offset, url=HOME if mode == "extra" else "")
    if not isinstance(result, dict) or result.get("error"):
        errors = {"account": WRONG, "identity": "请展开 Outlook 文件夹栏，确保只显示一个个人账号",
                  "loading": "Outlook 收件箱还未加载完成，请刷新网页后重试",
                  "tabs": "未能读取另一分类及已发送邮件", "sent": "未能完成其他分类和已发送邮件同步"}
        code = result.get("error") if isinstance(result, dict) else None
        raise chrome.ChromeError(errors.get(str(code), INVALID))
    who = result.get("address")
    if not isinstance(who, str) or not mail_settings.ADDR_RE.fullmatch(who):
        raise chrome.ChromeError(INVALID)
    if address and who != address:
        raise chrome.ChromeError(WRONG)
    for field in (("rows", "sent") if mode == "extra" else ("rows",)):
        rows = result.get(field)
        if not isinstance(rows, list) or len(rows) > 100 or (rows and not any(isinstance(x, dict) for x in rows)):
            raise chrome.ChromeError("无法识别 Outlook 列表中的邮件时间或格式")
    return result


def _text(value, limit):
    if not isinstance(value, str):
        return ""
    return re.sub(r"https?://\S+", "[链接]", " ".join(value.split()), flags=re.IGNORECASE)[:limit]


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _message(cfg, raw, address, mine, now):
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not 1 <= len(raw["id"]) <= 1024:
        return None
    at = raw.get("at")
    if type(at) is not int or not now - FIRST_WINDOW <= at <= now + (26 * 3600 if raw.get("folder") else 3600):
        return None
    subject, name, body = (_text(raw.get(k), n) for k, n in [("subject", 300), ("sender", 120), ("preview", 1000)])
    content = f"{subject} {name} {body}"
    if not subject or (outlook_eml.sensitive(f"{subject}\n{name}\n{body}") if raw.get("folder")
                       else CODES.search(content) or SENSITIVE.search(content)):
        return None
    email = _text(raw.get("email"), 256).lower()
    if not mail_settings.ADDR_RE.fullmatch(email):
        email = ""
    if not mine and (not email or email == address):
        return None
    conv = outlook_prefix(address) + "web-" + _digest(raw["id"])[:24]
    key = _digest(f"{conv}|{mine}|{at}|{subject}|{body}")[:40]
    notification = not mine and (ROBOT_RE.match(email) or "unsubscribe" in body.lower())
    row = {"key": key, "source": "mail", "channel": "mail", "conv": conv, "room_id": "",
           "msg_type": "text", "msg_time": at, "inbound": int(not mine), "at_me": 0,
           "sender": cfg.me if mine else (name if name and name != cfg.me else email or "未知发件人"),
           "sender_no": None if mine else email, "receiver": name if mine else cfg.me,
           "content": f"主题：{subject}\n\n[Outlook 网页摘要，非全文]\n" + ("" if notification else body),
           "quoted": "", "addrs": "{}"}
    preview = {"subject": subject, "sender": row["sender"], "at": at, "unread": raw.get("unread") is True}
    return row, bool(notification), preview


def _download(address, raw, row, offset):
    try:
        reader = READER.read_text(encoding="utf-8")
        result = chrome.run(reader, "download", address, raw, offset, url=HOME)
    except OSError:
        raise ValueError(INVALID) from None
    if isinstance(result, dict) and (result.get("error") == "account" or result.get("address", address) != address):
        raise chrome.ChromeError(WRONG)
    if not isinstance(result, dict) or result.get("error") or result.get("address") != address:
        raise ValueError(INVALID)
    return outlook_eml.parse(result.get("raw"), row, address, known_zone=offset is not None)


def _cached(cfg, old):
    if not old or not old["mail_files"]:
        return False
    return all(e.get("error") != "解析或保存失败" and ("blob" not in e or mail_files.path(cfg, e))
               for e in mail_files.entries(old))


def _details(cfg, con, address, rows, now, offset):
    """新信优先，失败的排到队尾。仅拿到摘要时不触发办理。"""
    state = json.loads(store.meta_get(con, "outlook:web:" + outlook_prefix(address), "{}"))
    skipped = set(state.get("filtered", [])) & rows.keys()
    retry = {key: i for i, key in enumerate(state.get("retry", []))}
    order = sorted(rows, key=lambda k: (retry.get(k, -1), -rows[k][0]["msg_time"]))
    ordered, delayed, failed = [], [], []
    attempts, deadline = 0, time.monotonic() + 45
    for key in order:
        if key in skipped:
            continue
        row, quiet, preview, raw = rows[key]
        old = con.execute("select msg_time,mail_files from messages where key=? and conv=? and source='mail'",
                          (key, row["conv"])).fetchone()
        full, msg = _cached(cfg, old), None
        if not full and raw.get("folder"):
            if attempts >= 5 or time.monotonic() >= deadline:
                delayed.append(key)
            else:
                attempts += 1
                try:
                    msg = _download(address, raw, row, offset)
                    if msg is None:
                        skipped.add(key)
                        continue
                    quiet = quiet or (bool(row["inbound"]) and is_robot(msg))
                    full = True
                except (ValueError, chrome.ChromeError) as exc:
                    if isinstance(exc, chrome.ChromeError) and (str(exc) == WRONG or not chrome.connected()):
                        raise
                    failed.append(key)
        at = old["msg_time"] if full and old and not msg else row["msg_time"]
        if at > now + 3600:
            at = outlook_eml.sent_at(msg) if msg else 0
            if not now - FIRST_WINDOW <= at <= now + 3600:
                continue
        link = {"key": key} if full or old or not raw.get("folder") else {}
        ordered.append(({**row, "msg_time": at}, quiet, {**preview, **link, "full": full, "at": at}, msg))
    return sorted(ordered, key=lambda item: item[0]["msg_time"]), delayed + failed, sorted(skipped)


def _save_message(cfg, con, row, quiet, msg):
    if msg:
        row = outlook_eml.materialize(cfg, row, msg)
        changed = con.execute("update messages set content=?, mail_files=?, msg_time=? where key=? and conv=? "
                              "and source='mail'",
                              (row["content"], row["mail_files"], row["msg_time"], row["key"], row["conv"]))
        if changed.rowcount:
            return 0
    return store.insert_message(con, row, processed=quiet)


def _fetch(cfg, previous, now, con):
    offset = previous.get("web_utc_offset_minutes")
    if offset is None:
        offset = cfg.extra.get("outlook", {}).get("web_utc_offset_minutes")
    if offset is not None and (type(offset) is not int or not -720 <= offset <= 840):
        raise chrome.ChromeError("Outlook 网页时区偏移应为 -720 至 840 之间的整数分钟")
    main = _read("inbox", previous.get("address", ""), offset=offset)
    address = main["address"]
    if address == mail_settings.load(cfg)["address"]:
        raise chrome.ChromeError("该地址已经是主邮箱")
    extra, warning = {"rows": [], "sent": []}, ""
    if not (main.get("complete") and main.get("emptySent")):
        try:
            extra = _read("extra", address, main.get("category", "") if main.get("other") else "", offset=offset)
        except chrome.ChromeError as exc:
            if str(exc) == WRONG or not chrome.connected():
                raise
            warning = "仅同步当前收件箱列表，" + str(exc)
    if extra.get("partial") == "sent":
        warning = "未能同步已发送邮件"
    received = main["rows"] + extra["rows"]
    rows = {}
    for mine, batch in ((False, received), (True, extra["sent"])):
        for raw in batch:
            item = _message(cfg, raw, address, mine, now)
            if item:
                row, quiet, preview = item
                legacy = raw.get("legacyAt")
                if type(legacy) is int and legacy != raw.get("at"):
                    old = _message(cfg, {**raw, "at": legacy}, address, mine, legacy)
                    if old and con.execute("select 1 from messages where key=? and conv=?",
                                           (old[0]["key"], row["conv"])).fetchone():
                        row = {**row, "key": old[0]["key"]}
                rows[row["key"]] = (row, quiet, preview, raw)
    ordered, retry, skipped = _details(cfg, con, address, rows, now, offset)
    if retry:
        warning = "；".join(filter(None, [warning, f"{len(retry)} 封暂时只有摘要，下轮重试"]))
    return address, ordered, {"last_sync": now, "received": len(received), "sent": len(extra["sent"]), "warning": warning,
                              "filtered": skipped, "retry": retry, "full": sum(p["full"] for _, _, p, _ in ordered),
                              "preview": [p for r, _, p, _ in reversed(ordered) if r["inbound"]][:3]}


def _commit(cfg, con, previous, result, bind):
    address, rows, stats = result
    with auth._locked(cfg):
        if (auth._load(cfg) != previous or not settings.ready(cfg) or store.meta_get(con, "paused") == "1"
                or "mail" not in settings.sources(cfg)):
            raise chrome.ChromeError("同步已暂停或设置已变更，请重新检查")
        if bind:
            auth._save(cfg, {"mode": "browser", "address": address, "enabled": True,
                             **({"web_utc_offset_minutes": previous["web_utc_offset_minutes"]}
                                if previous.get("web_utc_offset_minutes") is not None else {}),
                             "client_id": previous.get("client_id", "")})
            auth._pending.pop(auth._path(cfg), None)
        with con:
            added = sum(_save_message(cfg, con, row, quiet, msg) for row, quiet, _, msg in rows
                        if row['key'] not in stats['retry'])
            store.meta_set(con, "outlook:web:" + outlook_prefix(address), json.dumps({**stats, "added": added}))
        auth._errors.pop(auth._path(cfg), None)
    return {"ok": True, "received": stats["received"], "sent": stats["sent"], "added": added,
            "warning": stats["warning"], "full": stats["full"]}


def sync(cfg, con, now, *, bind=False):
    try:
        previous = auth._load(cfg)
        if cfg.guest or previous.get("refresh_token") or auth.status(cfg)["pending"]:
            raise chrome.ChromeError("请先断开微软 API 或完成当前授权")
        if not bind and (previous.get("mode") != "browser" or not previous.get("enabled")):
            raise chrome.ChromeError("请先连接并启用 Outlook 网页同步")
        if bind:
            chrome.connect()
        if not chrome.connected():
            raise chrome.ChromeError(chrome.RECONNECT)
        return _commit(cfg, con, previous, _fetch(cfg, previous, now, con), bind)
    except (chrome.ChromeError, auth.OutlookError) as e:
        if bind or str(e) == WRONG:
            chrome.disconnect()
        if auth.status(cfg)["mode"] == "browser" and auth.status(cfg)["enabled"]:
            auth._errors[auth._path(cfg)] = str(e)
        return {"ok": False, "error": str(e)}


def manual(app, con, bind):
    cfg = app.cfg
    if not settings.ready(cfg) or cfg.guest or store.meta_get(con, "paused") == "1":
        return {"ok": False, "error": "工作台已暂停或不可用"}
    fd = pipeline._lock(cfg.data_dir / "pull.lock")
    if fd is None:
        return {"ok": False, "error": "后台正在收取邮件，请稍后再试"}
    try:
        now = int(time.time())
        result = sync(cfg, con, now, bind=bind)
        if result["ok"] and result["added"]:
            with con:
                inbox.route_replies(con, now, cfg.me)
                sort.enqueue(con, cfg, app.conns, now)
            app.wake()
        return result
    finally:
        os.close(fd)
