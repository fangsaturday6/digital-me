"""企微：读走公司云坊网关的会话存档，发走 WAS（用 Key 主人本人的企微）。"""
import hashlib
import json
import re
import socket
import sqlite3
import sys
import time
import urllib.error
from pathlib import Path

from .. import config as config_mod
from .. import people, store
from ..http import http_multipart, http_text
from . import wecom_external
from .base import RISK_EXTERNAL, RISK_INTERNAL, Connector

QUOTE_RE = re.compile(r"\A这是一条引用/回复消息：\n.*?\n-{6}\n", re.S)


def own_words(text):
    """去掉企微引用/回复消息里被引用的那段，只留说话人自己写的：引用别人 @我 的话不算 @我。"""
    return QUOTE_RE.sub("", text or "", count=1)


PLACE = {"internal_direct": "私聊", "external_direct": "外部私聊", "internal_group": "内部群", "external_group": "外部群"}


def not_sent(e):
    """这个异常是不是确定请求没送到服务那里（连不上、域名解析不了、网关说后面的服务不在），可以放心重发。
    超时、服务内部出错这类，对方可能已经收下了，不算。"""
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (502, 503, 404)
    if isinstance(e, urllib.error.URLError):
        e = e.reason
    return isinstance(e, (ConnectionRefusedError, socket.gaierror)) and not isinstance(e, TimeoutError)


def is_image(data):
    """WAS 图片接口只收 JPEG、PNG、WebP（按内容认），其余一律当文件发。"""
    return data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")


def safe_name(name):
    """WAS 要的文件名：纯文件名、无控制字符和首尾空白，最多 241 字节。"""
    name = re.sub(r"[\x00-\x1f\x7f/\\]", "_", name).strip() or "文件"
    while len(name.encode()) > 241:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:-1] + dot + ext) if dot and stem else name[:-1]
    return name


class Wecom(Connector):
    name = "wecom"
    actions = ("send_text",)
    send_files = True
    notes = ("会话存档拿不到\"转发的聊天记录\"。对方说\"看看这个\"\"帮我看下\"却没有附带内容时，多半是转发了记录没拿到："
             "草稿别猜具体是什么事，reply.ask 写\"对方可能转发了聊天记录，存档读不到，先在企微里看一眼\"。")
    facts = ("会话存档拿不到\"转发的聊天记录\"：对方说\"看看这个\"\"帮我看下\"却没有附带内容时，多半是转发了记录、存档里读不到。")
    OVERLAP = 600            # 存档有延迟，每次往回多看 10 分钟
    FIRST_WINDOW = 4 * 3600  # 第一次拉最近 4 小时

    def __init__(self, cfg, http=None, staff=None, upload=None):
        self.cfg = cfg
        w = cfg.wecom
        self.ops = {int(k): v for k, v in w["ops"].items()}
        self.me_ids = set(w.get("me_ids", []))   # 本人的企微账号：群存档里 from 是账号，不是姓名
        self.archive_url = w["archive_url"]
        self.was_default = w.get("was_base_url", "")
        self.http = http or http_text
        self.upload = upload or http_multipart
        self.sleep = time.sleep
        self.staff = staff or self._staff

    # ---------- 读 ----------
    def _archive(self, op, begin, end, key):
        text = self.http("POST", self.archive_url,
                         {"Authorization": f"Bearer {key}", "Accept": "application/json", "Content-Type": "application/json"},
                         {"id": op, "args": {"msg_time_begin": begin, "msg_time_end": end}}, 40)
        payload = json.loads(text)
        res = payload.get("data", payload)
        res = res.get("result", res) if isinstance(res, dict) else res
        recs = (res.get("data") or {}).get("chat_records") if isinstance(res, dict) else None
        if not isinstance(recs, list):
            raise RuntimeError(f"会话存档 #{op} 没返回记录")
        return recs

    # ---------- 群名 ----------
    ROOM = "wecom:room:"     # meta 里的键：ROOM + room_id → 群名

    def remember_rooms(self, con, recs):
        """记下存档里带的群名（改名以最新一条为准），再给还开着、缺收件群的群回复补上。"""
        names = {}
        for x in sorted(recs, key=lambda r: int(r.get("msg_time") or 0)):
            if x.get("room_id") and (x.get("room_name") or "").strip():
                names[x["room_id"]] = x["room_name"].strip()
        for rid, name in names.items():
            store.meta_set(con, self.ROOM + rid, name)
        con.commit()
        for rid in names:
            to = self._group_target(con, f"g:{rid}")
            con.execute("update items set title=?, to_name=? where conv=? and source=? and kind='reply' and status='open'",
                        (names[rid], to, f"g:{rid}", self.name))
        con.commit()

    def _group_target(self, con, conv):
        """能直接发的群名；不知道群名、或有另一个群同名（WAS 按名字找群，会发错）就返回空。"""
        name = store.meta_get(con, self.ROOM + conv[2:], "")
        if not name:
            return ""
        same = con.execute("select count(*) from meta where substr(k,1,?)=? and v=?",
                           (len(self.ROOM), self.ROOM, name)).fetchone()[0]
        return name if same == 1 else ""

    def _with_db(self, fn):
        con = sqlite3.connect(self.cfg.db_path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            return fn(con)
        except sqlite3.OperationalError:   # 库还没建
            return ""
        finally:
            con.close()

    def conv_of(self, channel, rec):
        if channel.endswith("group"):
            return f"g:{rec.get('room_id')}"
        other = rec.get("to") if self.is_me(rec) else rec.get("from")
        return f"p:{channel}:{other}"

    @staticmethod
    def _img_url(p):
        """一段图片的地址：在 file_url 或 content 里（数字人版 11-16 查实的格式），只收 http(s)。"""
        return next((u for u in (p.get("file_url"), p.get("content")) if isinstance(u, str) and u.startswith(("http://", "https://"))), "")

    def to_messages(self, op, x):
        """一条存档记录 → 入库的消息列表。图文混排里的每张图另存一条图片消息（键 = 文字那条的键 + #img序号），
        这样下载、页面显示、交给模型读图都走图片消息原来的路。"""
        m = self.to_message(op, x)
        parts = x.get("mixed_contents") if x.get("msg_type") == "mixed" else None
        if not isinstance(parts, list):
            return [m]
        urls = [u for u in (self._img_url(p) for p in parts if isinstance(p, dict) and p.get("msg_type") == "image") if u]
        return [m] + [dict(m, key=f"{m['key']}#img{i}", msg_type="image", content=u, at_me=0) for i, u in enumerate(urls)]

    def is_me(self, x):
        return self.cfg.me in (x.get("from"), x.get("from_name")) or x.get("from") in self.me_ids

    def _at_me(self, channel, content):
        words = own_words(content)
        if channel == "external_group" and wecom_external.enabled(self.cfg):
            return any(re.search(r"(?<![a-zA-Z0-9_.+-])" + re.escape(a) + r"(?!\w)", words)
                       for a in self.cfg.at_me if a)
        return any(a in words for a in self.cfg.at_me)

    def to_message(self, op, x):
        channel = self.ops[op]
        content = x.get("content") if isinstance(x.get("content"), str) else json.dumps(x.get("content"), ensure_ascii=False)
        inbound = 0 if self.is_me(x) else 1
        key = hashlib.sha1(f"{op}|{x.get('from')}|{x.get('to')}|{x.get('room_id')}|{x.get('msg_time')}|{content}".encode()).hexdigest()
        msg_type = x.get("msg_type")
        if msg_type == "image" and self._img_url(x):   # 纯图片：地址可能只在 file_url 里
            content = self._img_url(x)
        parts = x.get("mixed_contents")
        if msg_type == "mixed" and isinstance(parts, list) and parts:   # 图文混排：内容在 mixed_contents 里，content 是空的
            content = "\n".join((p.get("content") or "") if p.get("msg_type") == "text" else "[图片]" if p.get("msg_type") == "image"
                                else f"[{p.get('msg_type')}]" for p in parts if isinstance(p, dict))
            msg_type = "text"   # 去重键已按原始记录算好，和改之前入库的那条对得上
        return {"key": key, "source": self.name, "channel": channel, "conv": self.conv_of(channel, x),
                "room_id": x.get("room_id"), "sender": x.get("from") if inbound else self.cfg.me,
                "sender_no": x.get("from_openid") if inbound else None, "receiver": x.get("to"),
                "msg_time": int(x.get("msg_time") or 0), "msg_type": msg_type, "content": content,
                "inbound": inbound, "at_me": int(self._at_me(channel, content))}

    def pull(self, con, now, log):
        key = config_mod.creds(self.cfg).get("BFF_KEY")
        if not key:
            return ["缺少云坊 Key（BFF_KEY）"]
        errors = []
        for op, channel in self.ops.items():
            since = int(store.meta_get(con, f"wecom:cursor:{op}", now - self.FIRST_WINDOW))
            recs = None
            for attempt in (1, 2):  # 只读接口，失败重试一次
                try:
                    recs = self._archive(op, max(0, since - self.OVERLAP), now, key)
                    break
                except Exception as e:  # noqa: BLE001
                    if attempt == 2:
                        errors.append(f"#{op}: {e}")
                        log(f"#{op} {channel}：没拉到（{e}）")
            if recs is None:
                continue
            self.remember_rooms(con, recs)
            n = sum(store.insert_message(con, m) for x in recs for m in self.to_messages(op, x))
            store.meta_set(con, f"wecom:cursor:{op}", now)
            log(f"#{op} {channel}：{len(recs)} 条，新 {n} 条")
        con.commit()
        return errors

    def pull_range(self, con, begin, end, log):
        """回拉一个指定窗口：只入库，processed 直接记 1（不进分拣），不动游标。返回错误列表。"""
        key = config_mod.creds(self.cfg).get("BFF_KEY")
        if not key:
            return ["缺少云坊 Key（BFF_KEY）"]
        errors = []
        for op, channel in self.ops.items():
            recs = None
            for attempt in (1, 2):  # 只读接口，失败重试一次
                try:
                    recs = self._archive(op, begin, end, key)
                    break
                except Exception as e:  # noqa: BLE001
                    if attempt == 2:
                        errors.append(f"#{op}: {e}")
                        log(f"#{op} {channel}：没拉到（{e}）")
            if recs is None:
                continue
            self.remember_rooms(con, recs)
            n = sum(store.insert_message(con, m, processed=1) for x in recs for m in self.to_messages(op, x))
            log(f"#{op} {channel}：{len(recs)} 条，新 {n} 条")
        con.commit()
        return errors

    def refresh(self, con, channel, since, now, log):
        """只补拉这一个渠道，不动游标；新消息照常等下一轮分拣。"""
        key = config_mod.creds(self.cfg).get("BFF_KEY")
        ops = [op for op, c in self.ops.items() if c == channel]
        if not key or not ops:
            return ["缺少云坊 Key（BFF_KEY）" if not key else f"没有 {channel} 的存档"]
        for op in ops:
            try:
                recs = self._archive(op, max(0, since - self.OVERLAP), now, key)
                n = sum(store.insert_message(con, m) for x in recs for m in self.to_messages(op, x))
                con.commit()
                log(f"发送前补拉 #{op}：新 {n} 条")
            except Exception as e:  # noqa: BLE001
                con.rollback()
                return [f"#{op}: {e}"]
        return []

    def explain(self, errors):
        if not errors:
            return ""
        if any("BFF_KEY" in e for e in errors):
            return "缺少云坊 Key，企微消息拉不了"
        if all("404" in e for e in errors):
            return "连不上公司内网，VPN 可能断了，连上后自动补拉"
        return "部分消息没拉到，下一轮补"

    def relevant(self, row):
        """私聊：任何新消息都看（我发的也看，用来关掉已经回过的）。群：只看 @我 的。"""
        return row["channel"].endswith("direct") or bool(row["at_me"])

    def only_at_me(self, channel):
        return channel.endswith("group")

    def direct(self, channel):
        return channel.endswith("direct")

    def label(self, conv, channel, rows):
        if conv.startswith("p:"):
            name = conv.split(":", 2)[2]
            return (name if name and name != "None" else "外部联系人"), PLACE.get(channel, channel)
        name = self._with_db(lambda con: store.meta_get(con, self.ROOM + conv[2:], ""))
        if name:
            return name, PLACE.get(channel, channel) + " · @我"
        # 没拿到群名，用最近说话的人拼一个
        me = self.cfg.me
        senders = []
        for r in reversed(rows):
            s = r["sender"]
            if s and s != me and s not in senders and not re.fullmatch(r"[A-Za-z0-9_]+", s):
                senders.append(s)
        if not senders:  # 群里只有工号或英文名时，也拿来用
            senders = list(dict.fromkeys(r["sender"] for r in reversed(rows) if r["sender"] and r["sender"] != me))
        head = "、".join(senders[:2]) or conv[2:10]
        return f"群（{head}等）", PLACE.get(channel, channel) + " · @我"

    # ---------- 做 ----------
    def reply_to(self, conv, channel, title):
        if channel in wecom_external.CHANNELS and wecom_external.enabled(self.cfg):
            return title if self._with_db(lambda con: wecom_external.target(con, conv, channel)) else ""
        if conv.startswith("g:"):
            return self._with_db(lambda con: self._group_target(con, conv))
        return title if channel == "internal_direct" else ""

    def risk(self, action, item):
        return RISK_INTERNAL if item["channel"] == "internal_direct" else RISK_EXTERNAL

    def _was(self, env, method, path, body=None):
        base = env.get("WAS_BASE_URL") or self.was_default
        text = self.http(method, base + path, {"Authorization": f"Bearer {env['WAS_API_KEY']}",
                                               "Accept": "application/json", "Content-Type": "application/json"}, body, 30)
        return json.loads(text, parse_int=str)

    def _staff(self, name):
        """按姓名查公司通讯录（模糊匹配），返回员工列表；查不了就抛异常。"""
        return people.call(self.cfg, "get-user-list", {"name": name, "page": 1, "page_size": 100}).get("list") or []

    def employee_no(self, name, wecom_id):
        """收件人的真实工号；不能确定是谁就返回空。存档里的 from_openid 是企微账号，多数人和工号不一样，不能直接当工号发。"""
        people = [x for x in self.staff(name) if x.get("state") == 1 and x.get("work_code")]
        if wecom_id:
            people = [x for x in people if (x.get("qw_id") or "").casefold() == wecom_id.casefold()]
        else:
            plain = lambda n: re.sub(r"(?<=[^\d\s(（])\s*(\d+|[(（][^()（）]*[)）])$", "", str(n or "").strip())  # noqa: E731  郑伟02369、郭晋(Doris) 按本名认
            people = [x for x in people if x.get("name") == name] or [x for x in people if plain(x.get("name")) == name]
            people = people if len({x["work_code"] for x in people}) == 1 else []
        return people[0]["work_code"] if len(people) == 1 else ""

    def act(self, action, con, item, text, files=()):
        if action != "send_text":
            raise ValueError(f"企微不支持动作 {action}")
        to_name = item["to_name"] if "to_name" in item.keys() else None  # 兼容 dict 和 sqlite3.Row
        if not to_name:
            return {"ok": False, "error": "这个要去企微里回"}
        env = config_mod.creds(self.cfg)
        if not env.get("WAS_API_KEY"):
            return {"ok": False, "error": "缺少 WAS Key，发不了"}
        channel = item["channel"] if "channel" in item.keys() else ""
        if channel == "external_direct" or item["conv"].startswith("p:external_direct:") or (
                channel == "external_group" and wecom_external.enabled(self.cfg)):
            target = wecom_external.target(con, item["conv"], channel) if wecom_external.enabled(self.cfg) else None
            if not target:
                return {"ok": False, "error": "无法确认外部会话的企微账号或群 ID，没发出去"}
            return self._send(env, target, to_name, text, files)
        if item["conv"].startswith("g:"):
            to_name = self._group_target(con, item["conv"])   # 按群 ID 现查：群可能刚改名，或冒出同名群
            if not to_name:
                return {"ok": False, "error": "群名对不上或有同名群，没发出去，去企微里回"}
            return self._send(env, {"recipient_name": to_name, "recipient_type": "group"}, to_name, text, files)
        row = con.execute("select sender_no from messages where conv=? and inbound=1 and sender_no is not null "
                          "order by msg_time desc limit 1", (item["conv"],)).fetchone()
        try:
            no = self.employee_no(to_name, row["sender_no"] if row else "")
        except Exception as e:  # noqa: BLE001
            print(f"通讯录查询失败：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return {"ok": False, "retry": True, "error": "通讯录查不了，没发出去，稍后再试"}
        if not no:
            return {"ok": False, "error": f"没找到{to_name}的工号，没发出去，去企微里回"}
        return self._send(env, {"recipient_employee_no": no, "recipient_type": "person"}, to_name, text, files)

    def send_to(self, con, item, name, text, files=()):
        """按姓名给公司里的人发。就是这个私聊的对方时用企微账号认人，免得同名认错。"""
        env = config_mod.creds(self.cfg)
        if not env.get("WAS_API_KEY"):
            return {"ok": False, "error": "缺少 WAS Key，发不了"}
        row = None
        if item["source"] == self.name and item["channel"] == "internal_direct":
            row = con.execute("select sender_no from messages where conv=? and inbound=1 and sender=? and sender_no is not null "
                              "order by msg_time desc limit 1", (item["conv"], name)).fetchone()
        try:
            no = self.employee_no(name, row["sender_no"] if row else "")
        except Exception as e:  # noqa: BLE001
            print(f"通讯录查询失败：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return {"ok": False, "retry": True, "error": "通讯录查不了，没发出去，稍后再试"}
        if not no:
            return {"ok": False, "error": f"通讯录里没有唯一的「{name}」，没发出去"}
        return self._send(env, {"recipient_employee_no": no, "recipient_type": "person"}, name, text, files)

    def _send(self, env, target, to_name, text, files=()):
        """先发文字，再一个个发附件（图片走图片接口，其他走文件接口）。中途没发成的，说清前面哪些已经发出去了。"""
        parts = ([("text", text)] if text else []) + [("file", f) for f in files]
        ids, done = [], []
        for n, (kind, x) in enumerate(parts):
            if n:   # 设备一次只办一条：上一段没办完就发下一段，上一段会被顶掉（12-21 实测文字秒失败）
                st = self._settle(ids[-1]["ext_id"])
                if st not in ("sent", "success"):
                    before = "、".join(done[:-1])
                    if st == "failed" and not before:   # 第一段就明说没送到：整条都没出去，可以重发
                        return {"ok": False, "retry": True, "error": f"{done[-1]}没送到{to_name}，后面的也没发"}
                    head = f"{before}已经发出去了，" if before else ""
                    if st == "failed":
                        return {"ok": False, "error": f"{head}{done[-1]}没送到，后面的没发"}
                    return {"ok": False, "unknown": True, "error": f"{head}{done[-1]}结果没确认，后面的没发，先别重发，去企微里看一眼"}
                ids[-1]["status"] = st
            r = self._send_one(env, target, to_name, kind, x)
            if not r.get("ok"):
                if done:   # 前面的已经发出去了：不重发，免得重复
                    sent = "、".join(done)
                    return {"ok": False, "error": f"{sent}已经发出去了，{r['error']}"}
                return r
            ids.append(r)
            done.append("文字" if kind == "text" else Path(x).name)
        last = ids[-1]
        return {"ok": True, "ext_id": last["ext_id"], "status": last.get("status"),
                **({"parts": [{"ext_id": x["ext_id"], "status": x.get("status")} for x in ids]} if len(ids) > 1 else {})}

    def _settle(self, ext_id, tries=20):
        """等这一段办完（最多约 40 秒），返回最后的状态。"""
        st = None
        for _ in range(tries):
            st = self.track(ext_id) or st
            if st in ("sent", "success", "failed", "uncertain"):
                return st
            self.sleep(2)
        return st

    def _send_one(self, env, target, to_name, kind, x):
        what = "" if kind == "text" else f"「{Path(x).name}」"
        if kind == "file":
            try:
                data = Path(x).read_bytes()
            except OSError:
                return {"ok": False, "error": f"{what}读不到了，没发出去"}
        try:
            if kind == "text":
                r = self._was(env, "POST", "/api/v1/open/messages/text", {"use_key_owner": True, **target, "text_content": x})
            else:
                path = "/api/v1/open/messages/" + ("image" if is_image(data) else "file") + "/upload"
                base = env.get("WAS_BASE_URL") or self.was_default
                r = json.loads(self.upload(base + path, {"Authorization": f"Bearer {env['WAS_API_KEY']}", "Accept": "application/json"},
                                           {"use_key_owner": "true", **target}, safe_name(Path(x).name), data, 120), parse_int=str)
        except Exception as e:  # noqa: BLE001  请求发出去了没有说不准的，不重发
            if not_sent(e):
                print(f"WAS 连不上：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
                return {"ok": False, "retry": True, "error": f"连不上企微发送服务，{what}没发出去"}
            return {"ok": False, "unknown": True, "error": f"{what}发送结果没确认，先别重发，去企微里看一眼"}
        if not isinstance(r, dict):
            return {"ok": False, "unknown": True, "error": f"{what}发送结果没确认，先别重发，去企微里看一眼"}
        msg = ((r.get("data") or {}).get("message") or {})
        if r.get("err_code") != "Com:Success" or not msg.get("id"):
            reason = str((r.get("data") or {}).get("reason") or r.get("err_code"))
            print(f"WAS 拒绝发送：{reason}", file=sys.stderr, flush=True)   # 原始报错只进日志，不上页面
            if "recipient employee not found" in reason:
                return {"ok": False, "error": f"企微发送里没有{to_name}这个人，没发出去，去企微里回"}
            return {"ok": False, "retry": True, "error": f"发送没成功，企微发送服务没收下{what}"}
        return {"ok": True, "ext_id": str(msg["id"]), "status": msg.get("status")}

    def notify_self(self, text):
        """给本人自己发一条企微提醒（按 [notify] wecom_to_employee_no）。只有确认发成功才返回 True。"""
        no = str(self.cfg.extra.get("notify", {}).get("wecom_to_employee_no") or "")
        env = config_mod.creds(self.cfg)
        if not no or not env.get("WAS_API_KEY"):
            return False
        r = self._was(env, "POST", "/api/v1/open/messages/text",
                      {"use_key_owner": True, "recipient_employee_no": no, "recipient_type": "person", "text_content": text})
        return isinstance(r, dict) and r.get("err_code") == "Com:Success" and bool(((r.get("data") or {}).get("message") or {}).get("id"))

    def track(self, ext_id):
        try:
            env = config_mod.creds(self.cfg)
            return ((self._was(env, "GET", f"/api/v1/open/messages/{ext_id}").get("data") or {}).get("message") or {}).get("status")
        except Exception:  # noqa: BLE001
            return None
