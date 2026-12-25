"""本机网页和接口，只绑 127.0.0.1。旧收件箱页面不改也能用；另外加了卡片和纠正相关的接口。"""
import base64
import binascii
import json
import re
import threading
import traceback
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote

from . import account, actions, connectors, engine, humans, rules, schedules, settings, settings_view, sites, distill, feedback, perms, mail_settings, media, meetings, notify, oslib, pipeline, proposals, skills, store, talk
from . import cards as cards_mod
from . import memory as memory_mod
from . import mail_files, outlook_auth, outlook_browser
from .mask import mask

MAX_BODY = 1024 * 1024
UPLOAD_FILES, UPLOAD_BYTES, UPLOAD_TOTAL = 9, 10 * 1024 * 1024, 30 * 1024 * 1024
GO_BODY = UPLOAD_TOTAL * 4 // 3 + MAX_BODY   # 去办时可以带附件（base64），请求体放宽
REMEMBER_MAX = 200
MEDIA_NAME_RE = re.compile(r"[0-9a-f]{16}\.(png|jpg|gif|webp)")
MEDIA_TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
WEB = Path(__file__).resolve().parent / "webui"
# 页面和 Agent 用得到的字段；ext_id、conv 这类内部字段不往外给
ITEM_FIELDS = ("id", "kind", "status", "card", "hint", "title", "where", "to_name", "draft", "action", "ask",
               "auto", "archived", "send_status", "sent_text", "time", "updated_at", "msgs", "orig_title", "link", "run",
               "source", "person", "parts", "talk", "closed_why", "ai_done", "mem", "replied", "always")
THREAD_MSGS = 40   # 对话页一次拉的消息条数


class App:
    def __init__(self, cfg, conns, llm):
        self.cfg, self.conns, self.llm = cfg, conns, llm
        self.talks = talk.Manager(cfg, conns)

    def wake(self):
        self.talks.wake()

    def reload_sources(self):
        """开关会议、邮件后马上生效；conns 是大家共用的同一个字典，原地换。"""
        self.cfg.sources[:] = settings.sources(self.cfg)
        for k in [k for k in self.conns if k not in self.cfg.sources]:
            del self.conns[k]
        for k in self.cfg.sources:
            if k not in self.conns:
                self.conns[k] = connectors.REGISTRY[k](self.cfg)

    def cards_and_errors(self):
        return cards_mod.load_for(self.cfg)   # 个人技能 + 团队技能；每次都重读，本人改了技能文件马上生效

    def cards(self):
        return self.cards_and_errors()[0]

    def con(self):
        return store.connect(self.cfg.db_path)


def _current_outlook_mail(cfg, conv):
    """允许查看已绑定网页账号的本机缓存，Chrome 重连不影响已读到的原文。"""
    if cfg.guest or "mail" not in cfg.sources:
        return False
    state = outlook_auth.status(cfg)
    return (state["mode"] == "browser" and state["connected"] and state["enabled"]
            and (conv or "").startswith(connectors.mail.outlook_prefix(state["address"]) + "web-"))


def _mail_attachments(cfg, m):
    files = []
    for index, entry in enumerate(mail_files.entries(m)):
        name = mask(entry["name"], cfg.mask_extra)
        p = mail_files.path(cfg, entry)
        if p is None:
            files.append({"name": name, "error": entry.get("error") or "本地文件不存在"})
        else:
            files.append({"name": name, "url": f"/mail-files/{m['key']}/{index}", "image": p.suffix[1:] in MEDIA_TYPES})
    return files


def _msg_json(cfg, m):
    d = {"key": m["key"], "who": "我" if not m["inbound"] else m["sender"], "mine": not m["inbound"],
         "time": time.strftime("%H:%M", time.localtime(m["msg_time"])), "t": m["msg_time"],
         "text": mask(m["content"], cfg.mask_extra) if m["msg_type"] == "text" else f"[{m['msg_type']}]"}
    if m["msg_type"] == "image":
        d["text"] = "[图片]"
        name = media.local_name(cfg, media.media_url(m["content"]))   # 只认本地已有的，不在这里下载
        if name:
            d["image"] = "/media/" + name
    elif m["msg_type"] == "file":
        d["text"] = f"[文件] {media.file_name(m['content'])}"
    elif m["source"] == "mail" and m["msg_type"] == "text" and "mail" in cfg.sources:
        if files := _mail_attachments(cfg, m):
            d["attachments"] = files
    return d


def replied(con, cfg, it):
    """回过的话 {text, t}；没回过返回 None。answered 里有判断不用回而关掉的，所以要找到本人那句话才算。"""
    if it["kind"] != "reply" or it["status"] not in ("sent", "done", "answered"):
        return None
    if it["status"] != "answered" and it["sent_text"]:
        return {"text": mask(it["sent_text"], cfg.mask_extra), "t": it["updated_at"]}
    m = con.execute("select * from messages where conv=? and inbound=0 and msg_time>=? order by msg_time limit 1",
                    (it["conv"], it["last_msg_time"] or 0)).fetchone()
    return {"text": _msg_json(cfg, m)["text"], "t": m["msg_time"]} if m else None


def items_json(con, cfg, all_cards=None):
    out, parts, mems = [], {}, memory_mod.load_all(cfg)
    on, ready = perms.load(cfg)["allow"], {}
    outlook = None

    def always(card):   # 这类活最近 10 次都原样采纳、还没放权：卡片上多一个「以后这类直接办」
        if card and card not in ready:
            c = (all_cards or {}).get(card)
            ready[card] = bool(c) and feedback.upgrade_ready(con, c, f"Start({card})" in on)
        return ready.get(card, False)
    for c in con.execute("select * from item_parts order by created_at, id"):
        parts.setdefault(c["item_id"], []).append(
            {"id": c["id"], "title": c["title"], "action": c["action"] or "", "t": c["last_msg_time"] or c["created_at"] or 0})
    for it in con.execute("select * from items where " + connectors.off_sql(cfg) +
                          " order by status in ('open','unknown') desc, last_msg_time desc limit 200"):
        d = dict(it)
        d["where"] = d.pop("place")
        d["time"] = time.strftime("%H:%M", time.localtime(d["last_msg_time"] or d["created_at"] or 0))
        msgs = con.execute("select * from messages where conv=? and msg_time<=? order by msg_time desc limit 8",
                           (d["conv"], d["last_msg_time"] or 2**31)).fetchall()[::-1]
        if it["source"] == "meetings":   # 会议对话很长，列表里不带，点开再拉
            msgs = []
        d["msgs"] = [_msg_json(cfg, m) for m in msgs]
        d["replied"] = replied(con, cfg, it)
        d["parts"] = parts.get(d["id"], [])
        d["talk"] = talk.brief(con, d["id"])
        d["ai_done"] = it["kind"] == "todo" and it["status"] == "done" and bool(it["ai_done"])
        d["person"] = re.sub(r"^来自 | · [^·]*$", "", it["place"] or "") if it["kind"] == "todo" else it["title"]
        d["mem"] = memory_mod.labels(mems, d.get("mem"))
        d["link"] = d.get("link") if re.match(r"https?://[^\s\"'<>]+$", d.get("link") or "") else ""
        d["always"] = always(d.get("card")) if d["status"] in ("open", "unknown") else False
        item = {k: d.get(k) for k in ITEM_FIELDS}
        if it["source"] == "mail" and (it["conv"] or "").startswith("o:"):
            if outlook is None:
                outlook = outlook_auth.status(cfg)
            browser = connectors.mail.browser_reply(it["conv"], outlook)
            item = {**item, "outlook": "browser" if browser else "graph", "always": False,
                    "to_name": "" if browser else item["to_name"]}
        out.append(item)
    return out


def thread_json(con, cfg, item_id):
    """事项所在会话最近 THREAD_MSGS 条消息，按时间升序；事项之后新来的也带上。找不到（或来源停用）返回 None。"""
    it = con.execute("select * from items where id=? and " + connectors.off_sql(cfg), (item_id,)).fetchone()
    if it is None:
        return None
    if it["source"] == "meetings":   # 会议：原话前后那几段
        return _marked(cfg, meetings.around(con, it), evidence(con, it))
    msgs = con.execute("select * from messages where conv=? order by msg_time desc limit ?",
                       (it["conv"], THREAD_MSGS)).fetchall()[::-1]
    out = _marked(cfg, msgs, evidence(con, it))
    others = elsewhere_parts(con, it)
    if not others:
        return out
    where = {it["conv"]: _where(it)}
    for p in others:   # 别的会话里并进来的：那边到并进来为止的话，标上是哪个会话
        where.setdefault(p["conv"], _where(p))
        out += _marked(cfg, con.execute("select * from messages where conv=? and msg_time<=? order by msg_time desc limit ?",
                                        (p["conv"], p["last_msg_time"] or 2**31, THREAD_MSGS)).fetchall()[::-1], evidence(con, it))
    seen, merged = set(), []
    for m in sorted(out, key=lambda m: m["t"]):
        if m["key"] not in seen:
            seen.add(m["key"])
            merged.append(m)
    conv_of = {r["key"]: r["conv"] for r in con.execute(
        f"select key, conv from messages where key in ({','.join('?' * len(merged))})", [m["key"] for m in merged])}
    return [{**m, "where": where.get(conv_of.get(m["key"]), "")} for m in merged]


def _where(it):
    return re.sub(r"^来自 ", "", it["place"] or "")


def elsewhere_parts(con, it):
    """并进这件事、但来自别的会话的那几条（会议除外）。"""
    return store.parts(con, it["id"], other_than=it["conv"], no_meetings=True)


def evidence(con, it):
    """这件事（连同并进来的）是从哪几条消息看出来的：消息 key 的集合。"""
    out = set()
    for r in [it, *store.parts(con, it["id"])]:
        try:
            out.update(k for k in json.loads(r["msg_keys"] or "[]") if isinstance(k, str))
        except ValueError:
            pass
    return out


def _marked(cfg, msgs, keys):
    return [{**_msg_json(cfg, m), "hit": m["key"] in keys} for m in msgs]


SOURCE_NAMES = {"wecom": "企微", "mail": "邮件", "meetings": "会议", "buyer": "采购数字人"}
CHANNELS = {"internal_direct": "私聊", "external_direct": "外部私聊", "internal_group": "内部群", "external_group": "外部群", "mail": "邮件"}


def source_of(con, app, source, day="", t=0):
    """记忆里记的来源 → 给人看的一句话、能不能点开看原话。source 形如 "wecom p:internal_direct:张三"、
    "proposal p-fact-x"、"本人记下"。"""
    source = str(source or "").strip()
    if source.startswith("proposal "):
        p = con.execute("select * from proposals where id=?", (source.split(" ", 1)[1],)).fetchone()
        if p is None:
            return {"label": "来源没记下", "conv": "", "t": 0}
        body = json.loads(p["body"] or "{}")
        return source_of(con, app, body.get("source"), "", body.get("t") or p["created_at"] or 0)
    name, _, conv = source.partition(" ")
    if name not in SOURCE_NAMES or not conv:
        return {"label": source or "来源没记下", "conv": "", "t": 0}
    if not t:
        try:   # 只记了日期的：看到那天结束为止的话
            t = int(time.mktime(time.strptime(day, "%Y-%m-%d"))) + 86399
        except ValueError:
            t = 2**31
    msgs = con.execute("select * from messages where conv=? and msg_time<=? order by msg_time desc limit ?",
                       (conv, t, THREAD_MSGS)).fetchall()
    who, where = conv, SOURCE_NAMES[name]
    if msgs:
        c = app.conns.get(name)
        channel = msgs[0]["channel"] or ""
        who = c.label(conv, channel, msgs[::-1])[0] if c else conv.split(":")[-1]
        where = CHANNELS.get(channel, where)
    elif name == "mail":
        who = ""
    elif conv.startswith("p:"):
        who, where = conv.split(":")[-1], CHANNELS.get(conv.split(":")[1], where)
    elif conv.startswith("g:"):
        who, where = "群聊", "企微"
    at = msgs[0]["msg_time"] if msgs else 0
    return {"label": " · ".join(x for x in (who, where, time.strftime("%m-%d %H:%M", time.localtime(at)) if at else day) if x),
            "conv": conv if msgs else "", "t": t}


def source_msgs(con, app, src):
    if not src["conv"]:
        return []
    msgs = con.execute("select * from messages where conv=? and msg_time<=? order by msg_time desc limit 15",
                       (src["conv"], src["t"])).fetchall()[::-1]
    return [_msg_json(app.cfg, m) for m in msgs]


def proposal_source(con, app, p):
    body = p["body"] if isinstance(p["body"], dict) else json.loads(p["body"] or "{}")
    if p["kind"] not in ("fact", "memory"):
        return {"label": "", "conv": "", "t": 0}
    return source_of(con, app, body.get("source"), "", body.get("t") or p["created_at"] or 0)


def _today():
    return time.strftime("%Y-%m-%d")


def memory_json(cfg):
    return memory_mod.memory_json(cfg, _today())


def memory_view(con, app):
    """页面用：每条带上给人看的来源。"""
    d = memory_json(app.cfg)
    for group in d.values():
        for m in group:
            s = source_of(con, app, m["source"], m["updated"] or m["created"])
            m["source_label"], m["has_msgs"] = s["label"], bool(s["conv"])
    from . import dream
    try:
        last = dream.last_dream(app.cfg)
    except Exception:  # noqa: BLE001  git 不在或仓库坏了：页面照常，只是不显示整理结果
        last = None
    return {**d, "dream": {"n": last["n"], "at": last["at"]} if last else None}


def remember(cfg, text, type_="fact"):
    """把一句话直接记下：fact 规则和入口，feedback 本人的要求。网页"记住"和命令行 remember 共用。"""
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= REMEMBER_MAX:
        return {"ok": False, "error": f"写一句话，1 到 {REMEMBER_MAX} 个字"}
    if type_ not in memory_mod.NOTE_TYPES:
        return {"ok": False, "error": "请求格式不对"}
    m = memory_mod.add_fact(cfg, text.strip(), "本人记下", _today(), type_=type_)
    return {"ok": True, "name": m.name}


def buyer_url(app):
    """采购数字人页面的地址：只在配了 buyer 来源、并且是 http(s) 地址时给页面，页面只用来开新标签。"""
    b = app.conns.get("buyer")
    url = str(getattr(b, "url", "") or "")
    return url if re.match(r"https?://[^\s\"'<>]+$", url) else ""


def state_json(con, cfg=None):
    return {"last_pull": int(store.meta_get(con, "last_pull", 0)), "paused": store.meta_get(con, "paused") == "1",
            "last_error": store.meta_get(con, "last_error", ""),
            "profile_draft": bool(cfg is not None and (cfg.home / "profile.draft.md").exists()),
            "buyer_down": (cfg is None or "buyer" in cfg.sources) and store.meta_get(con, "buyer:down") == "1",
            "meetings": cfg is not None and "meetings" in cfg.sources,
            "mail": cfg is not None and "mail" in cfg.sources,
            "user": cfg.user if cfg else "", "me": cfg.me if cfg else "", "guest": bool(cfg and cfg.guest),
            "setup": settings.load(cfg)["setup"] if cfg else "",
            "ready": cfg is None or settings.ready(cfg), "settings": settings.to_json(cfg) if cfg else None,
            "settings_bad": settings_view.bad(cfg) if cfg else [],
            "asks": open_asks(con), "notices": notify.pending(con), "counts": counts(con, cfg)}


def counts(con, cfg=None):
    off = connectors.off_sql(cfg) if cfg is not None else "1=1"
    one = lambda sql: con.execute(sql + " and archived=0 and " + off).fetchone()[0]  # noqa: E731
    todos_on = cfg is None or settings.load(cfg)["todos"]
    return {"todos": one("select count(*) from items where kind='todo' and status='open' and source!='memory'") if todos_on else 0,
            "replies": one("select count(distinct case when source='mail' and conv glob 'o:*' then 'o:'||id "
                           "else 't:'||coalesce(nullif(title,''),id) end) from items "
                           "where kind='reply' and status in ('open','unknown')")}


def open_asks(con):
    """正等本人同意的动作：客户端用来挂角标、弹通知。"""
    return [{"id": r["id"], "item_id": r["item_id"], "title": r["title"]} for r in con.execute(
        "select a.id, t.item_id, i.title from talk_asks a join talks t on t.id=a.talk_id "
        "join items i on i.id=t.item_id where a.status='open' order by a.id")]


def reveal(cfg, talk_id):
    """在访达里打开这件事的文件夹。"""
    d = talk.talk_dir(cfg, talk_id) / "work"
    if not d.is_dir():
        return {"ok": False, "error": "找不到这次办理"}
    oslib.open_path(d)
    return {"ok": True}


# 直接打开的只有看的东西；脚本、程序、压缩包一律只在访达里指出来，免得一点就执行
OPEN_EXT = {".html", ".htm", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".md", ".txt", ".csv", ".json",
            ".docx", ".xlsx", ".pptx", ".mp4", ".mp3"}


def open_file(cfg, talk_id, path):
    """打开这件事文件夹里的一个文件；文件夹和不能直接打开的在访达里指出来。"""
    root = (talk.talk_dir(cfg, talk_id) / "work").resolve()
    try:
        p = (root / path).resolve()
        found = p.is_relative_to(root) and p.exists()
    except (OSError, ValueError, RuntimeError):
        found = False
    if not found:
        return {"ok": False, "error": "这个文件不在了"}
    direct = p.is_file() and p.suffix.lower() in OPEN_EXT
    oslib.open_path(p, show_only=not direct)
    return {"ok": True}


def uploads(files):
    """去办带的附件 [{name, data(base64)}] → [(文件名, 内容)]。格式不对返回 None，太多太大返回一句说明。"""
    if files is None:
        return []
    if not isinstance(files, list) or not all(isinstance(f, dict) and isinstance(f.get("name"), str)
                                              and isinstance(f.get("data"), str) for f in files):
        return None
    if len(files) > UPLOAD_FILES:
        return f"一次最多带 {UPLOAD_FILES} 个附件"
    out = []
    for f in files:
        try:
            data = base64.b64decode(f["data"], validate=True)
        except (ValueError, binascii.Error):
            return None
        if not 0 < len(data) <= UPLOAD_BYTES:
            return f"「{f['name'][:40]}」{'是空的' if not data else '超过 10MB'}，带不了"
        out.append((f["name"][:200], data))
    if sum(len(d) for _, d in out) > UPLOAD_TOTAL:
        return "附件加起来超过 30MB，分几次发"
    return out


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        timeout = 15   # 对方不发数据就别一直占着线程

        def log_message(self, *a):
            pass

        def _json(self, obj, code=200, *, private=False):
            b = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if private:
                self.send_header("Cache-Control", "no-store")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def _length(self):
            """Content-Length 转成非负整数；写得不对返回 None。"""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            return n if n >= 0 else None

        def _body(self, n):
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if not isinstance(body, dict):
                raise ValueError("body not dict")
            return body

        def _local_only(self):
            port = self.server.server_address[1]
            return self.headers.get("Origin") in (None, f"http://127.0.0.1:{port}", f"http://localhost:{port}")

        def _host_ok(self):
            port = self.server.server_address[1]
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def do_GET(self):
            if not self._host_ok():
                return self._json({"error": "forbidden"}, 403)
            try:
                self._get()
            except Exception:
                traceback.print_exc()
                self._json({"ok": False, "error": "出错了，稍后再试"}, 500)

        def _get(self):
            if self.path.startswith(outlook_auth.CALLBACK + "?") and "mail" in app.conns:
                result = outlook_auth.callback(app.cfg, self.path.partition("?")[2])
                body = result.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            con = app.con()
            try:
                if self.path in ("/", "/index.html"):
                    b = (WEB / "index.html").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                elif self.path.startswith("/media/"):
                    self._media(self.path[len("/media/"):])
                elif self.path.startswith("/mail-files/") and "mail" in app.conns:
                    self._mail_file(con)
                elif self.path == "/api/items":
                    self._json({"state": state_json(con, app.cfg), "items": items_json(con, app.cfg, app.cards())})
                elif self.path in ("/api/state", "/api/state?client=1"):
                    if self.path.endswith("client=1"):   # 工作台来问：记下它开着，提醒就交给它发
                        notify.seen(con)
                    self._json(state_json(con, app.cfg))
                elif self.path == "/api/cards":
                    all_cards, errors = app.cards_and_errors()
                    stats = feedback.stats(con, all_cards, app.cfg)
                    for s in stats:
                        s["body"] = all_cards[s["name"]].body
                        s["team"] = bool(all_cards[s["name"]].team)
                        c = all_cards[s["name"]]
                        s["tools"] = [[p, r] for p, r in c.tools]
                        s["mode"], s["prepare"] = c.mode, c.prepare
                    unsorted = con.execute("select count(*) from items where card='' and hint!='' and archived=0 and " + connectors.no_distill_sql() + " and " + connectors.off_sql(app.cfg) + " "
                                           "and status in ('open','unknown') and created_at>?", (int(time.time()) - distill.CARD_WINDOW,)).fetchone()[0]
                    self._json({"cards": stats, "reject_reasons": list(feedback.REJECT_REASONS), "errors": errors,
                                "unsorted": unsorted,
                                "buyer_url": buyer_url(app)})
                elif self.path == "/api/proposals":
                    out = proposals.list_open(con)
                    for p in out:
                        s = proposal_source(con, app, p)
                        p["source_label"], p["has_msgs"] = s["label"], bool(s["conv"])
                    self._json({"proposals": out})
                elif re.fullmatch(r"/api/proposals/[\w-]+/msgs", self.path):
                    p = con.execute("select * from proposals where id=?", (self.path.split("/")[3],)).fetchone()
                    self._json({"msgs": source_msgs(con, app, proposal_source(con, app, p))} if p
                               else {"ok": False, "error": "找不到这条提议"}, 200 if p else 404)
                elif re.fullmatch(r"/api/memory/[^/]{1,80}/msgs", self.path):
                    m = memory_mod.load_all(app.cfg).get(self.path.split("/")[3])
                    self._json({"msgs": source_msgs(con, app, source_of(con, app, m.meta.get("source"),
                                                    m.meta.get("updated") or m.meta.get("created") or ""))} if m
                               else {"ok": False, "error": "找不到这条记忆"}, 200 if m else 404)
                elif re.fullmatch(r"/api/talks/\d+(\?after=\d+)?", self.path):
                    head, _, after = self.path.partition("?after=")
                    d = talk.to_json(con, app.cfg, int(head.rsplit("/", 1)[1]), int(after or 0))
                    self._json(d if d else {"ok": False, "error": "找不到这次办理"}, 200 if d else 404)
                elif self.path == "/api/meetings" and "meetings" in app.conns:
                    self._json({"meetings": meetings.list_json(con, app.cfg)})
                elif re.fullmatch(r"/api/meetings/[\w-]{1,60}/msgs", self.path) and "meetings" in app.conns:
                    d = meetings.msgs_json(con, app.cfg, self.path.split("/")[3])
                    self._json(d if d else {"ok": False, "error": "找不到这场会"}, 200 if d else 404)
                elif self.path == "/api/settings/mail" and "mail" in app.conns:
                    self._json(mail_settings.to_json(app.cfg))
                elif self.path == "/api/settings/outlook" and "mail" in app.conns and not app.cfg.guest:
                    self._json(outlook_browser.view(app.cfg, con))
                elif re.fullmatch(r"/api/settings/outlook/message/[0-9a-f]{40}", self.path) and "mail" in app.conns:
                    self._outlook_message(con, self.path.rsplit("/", 1)[1])
                elif self.path == "/api/humans":
                    self._json({"humans": humans.list_json(), "me": app.cfg.user})
                elif self.path == "/api/settings":
                    self._json(settings_view.to_json(con, app.cfg, app.cards(), "mail" in app.conns))
                elif self.path == "/api/rules":
                    self._json(rules.to_json(app.cfg, con))
                elif self.path == "/api/account":
                    self._json(account.to_json(app.cfg))
                elif self.path == "/api/engine":
                    self._json(engine.to_json(app.cfg))
                elif self.path == "/api/schedules":
                    self._json(schedules.to_json(con, app.cfg))
                elif self.path == "/api/sites":
                    self._json(sites.to_json(app.cfg))
                elif self.path == "/api/auto":
                    self._json(settings_view.auto_view(con, app.cfg))
                elif self.path == "/api/grants":
                    self._json({"grants": settings_view.grants(app.cfg, app.cards())})
                elif self.path == "/api/memory/versions":
                    from . import dream
                    self._json({"versions": dream.versions(app.cfg), "last_dream": dream.last_dream(app.cfg)})
                elif re.fullmatch(r"/api/memory/versions/[0-9a-f]{7,40}", self.path):
                    from . import dream
                    d = dream.diff(app.cfg, self.path.rsplit("/", 1)[1])
                    self._json({"diff": d} if d is not None else {"ok": False, "error": "找不到这一版"}, 200 if d is not None else 404)
                elif self.path.startswith("/api/memory/search?q="):
                    self._json({"found": memory_mod.search(app.cfg, unquote(self.path.split("=", 1)[1]))})
                elif self.path == "/api/memory":
                    self._json(memory_view(con, app))
                elif re.fullmatch(r"/api/items/[\w-]+/msgs", self.path):
                    msgs = thread_json(con, app.cfg, self.path.split("/")[3])
                    self._json({"msgs": msgs} if msgs is not None else {"ok": False, "error": "找不到这条"},
                               200 if msgs is not None else 404)
                elif self.path == "/api/report":
                    self._json({"text": store.meta_get(con, "report:latest", "") or "",
                                "at": int(store.meta_get(con, "report:at", 0) or 0)})
                else:
                    self._json({"error": "not found"}, 404)
            finally:
                con.close()

        def _outlook_message(self, con, key):
            if not self._local_only() or self.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin"):
                return self._json({"error": "forbidden"}, 403)
            m = con.execute("select * from messages where key=? and source='mail' and msg_type='text'", (key,)).fetchone()
            if not m or not _current_outlook_mail(app.cfg, m["conv"]):
                return self._json({"error": "找不到这封 Outlook 邮件"}, 404)
            self._json({"message": _msg_json(app.cfg, m)}, private=True)

        def _mail_file(self, con):
            if not self._local_only() or self.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin"):
                return self._json({"error": "forbidden"}, 403)
            match = re.fullmatch(r"/mail-files/([0-9a-f]{40})/([0-9]{1,3})", self.path)
            if not match or "mail" not in app.cfg.sources:
                return self._json({"error": "not found"}, 404)
            m = con.execute("select * from messages where key=? and source='mail' and msg_type='text'", (match[1],)).fetchone()
            if m and (m["conv"] or "").startswith("o:") and m["conv"].rpartition(":")[2].startswith("web-"):
                if not _current_outlook_mail(app.cfg, m["conv"]):
                    return self._json({"error": "not found"}, 404)
            files = mail_files.entries(m) if m else []
            index = int(match[2])
            p = mail_files.path(app.cfg, files[index]) if index < len(files) else None
            if p is None:
                return self._json({"error": "not found"}, 404)
            b = p.read_bytes()
            image_type = MEDIA_TYPES.get(p.suffix[1:])
            self.send_response(200)
            self.send_header("Content-Type", image_type or "application/octet-stream")
            if not image_type:
                name = mask(files[index]["name"], app.cfg.mask_extra)
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name, safe=""))
            self.send_header("Content-Length", str(len(b)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def _media(self, name):
            if not MEDIA_NAME_RE.fullmatch(name):
                return self._json({"error": "not found"}, 404)
            p = media.media_dir(app.cfg) / name
            if not p.is_file():
                return self._json({"error": "not found"}, 404)
            b = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", MEDIA_TYPES[name.rsplit(".", 1)[1]])
            self.send_header("Content-Length", str(len(b)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers()
            self.wfile.write(b)

        def do_POST(self):
            if not self._host_ok() or not self._local_only():
                return self._json({"error": "forbidden"}, 403)
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._json({"ok": False, "error": "请求格式不对"}, 415)
            n = self._length()
            if n is None:
                return self._json({"ok": False, "error": "请求格式不对"}, 400)
            if n > (GO_BODY if re.fullmatch(r"/api/items/[\w-]+/go", self.path) else MAX_BODY):
                left = min(n, 8 * MAX_BODY)   # 把请求体读掉再回，免得对方收到连接重置
                while left > 0:
                    chunk = self.rfile.read(min(left, 65536))
                    if not chunk:
                        break
                    left -= len(chunk)
                return self._json({"ok": False, "error": "请求太大"}, 413)
            try:
                body = self._body(n)
            except (ValueError, RecursionError):
                return self._json({"ok": False, "error": "请求格式不对"}, 400)
            try:
                self._post(body)
            except Exception:
                traceback.print_exc()
                self._json({"ok": False, "error": "出错了，稍后再试"}, 500)

        def _admin(self, body):
            """人、规则、账号、开关。不是这些路径返回 None。"""
            p = self.path
            if p == "/api/humans":
                return humans.create(body.get("name"), body.get("employee_no"))
            m = re.fullmatch(r"/api/humans/([\w-]{1,32})/(disable|enable|delete|auto)", p)
            if m:
                user, how = m.groups()
                if how == "auto":
                    return humans.set_auto(user, "off") if body.get("mode") == "off" else {"ok": False, "error": "请在规则里逐条开启"}
                if how == "enable":
                    return humans.enable(user)
                if user == app.cfg.user:
                    return {"ok": False, "error": "先切到别人再操作"}
                return humans.disable(user) if how == "disable" else humans.delete(user)
            if p == "/api/settings/auto":
                return settings.set_auto(app.cfg, "off") if body.get("mode") == "off" else {"ok": False, "error": "请在规则里逐条开启"}
            if p == "/api/settings/cap":
                if body.get("name") == "todos" and body.get("on") is False:
                    con = app.con()
                    try:
                        if con.execute("select 1 from talks where status='running' limit 1").fetchone():
                            return {"ok": False, "error": "有事情正在办，先停下再关"}
                    finally:
                        con.close()
                r = settings.set_cap(app.cfg, body.get("name"), body.get("on"))
                if r["ok"]:
                    app.reload_sources()
                    if body.get("name") == "mail" and not body.get("on"):
                        outlook_browser.chrome.disconnect()
                return r
            if p == "/api/rules":
                return rules.save_items(app.cfg, body.get("items"), body.get("base"))
            if p == "/api/rules/restore":
                return rules.restore(app.cfg, body.get("id"), body.get("base") or "")
            if p == "/api/account":
                return account.save(app.cfg, body)   # serve 里的拉取线程每轮现查账号，核对过下一轮就开始拉
            if p == "/api/account/test":
                return account.test_send(app.cfg, app.conns["wecom"]) if "wecom" in app.conns else {"ok": False, "error": "没接企微"}
            if p == "/api/account/confirm":
                return account.confirm(app.cfg)
            if p == "/api/engine":
                return engine.save(app.cfg, body)
            if p == "/api/engine/test":
                return engine.test(app.cfg)
            if p == "/api/engine/setup":
                return engine.setup(app.cfg, body)
            if p == "/api/browser/show":
                return sites.show_browser(app.cfg)
            if p == "/api/sites":
                return sites.save(app.cfg, body)
            m = re.fullmatch(r"/api/sites/([0-9a-f]{8})(/delete|/login)?", p)
            if m:
                if m[2] == "/login":
                    r = sites.login(app.cfg, m[1])
                    return {"ok": r["ok"], **({"text": r["text"]} if r["ok"] else {"error": r["text"]})}
                return sites.delete(app.cfg, m[1]) if m[2] else sites.save(app.cfg, body, m[1])
            m = re.fullmatch(r"/api/schedules(?:/(\d{1,9})(/on|/off|/delete|/run)?)?", p)
            if m:
                con, sid = app.con(), int(m[1]) if m[1] else None
                try:
                    if m[2] in ("/on", "/off"):
                        return schedules.switch(con, sid, m[2] == "/on")
                    if m[2] == "/delete":
                        return schedules.delete(con, sid)
                    if m[2] == "/run":
                        return schedules.run_now(con, sid, app.talks.start)
                    return schedules.save(con, body, sid)
                finally:
                    con.close()
            return None

        def _post(self, body):
            con = app.con()
            try:
                if self.path == "/api/notices/opened":   # 点开了推送：记下多久点开的（日报里算推得值不值）
                    item = body.get("item")
                    if not isinstance(item, str):
                        return self._json({"ok": False, "error": "请求格式不对"}, 400)
                    return self._json({"ok": True, "n": notify.opened(con, item)})
                m = re.fullmatch(r"/api/items/([\w-]+)/(send|done|drop|wrong|reopen|edit|card|go|merge|split|skill|skill-draft)", self.path)
                if m:
                    item_id, how = m.groups()
                    why = settings.go_block(app.cfg) if how in ("prepare", "session") else ""
                    if why:
                        return self._json({"ok": False, "error": why})
                    if how == "send":
                        text = body.get("text")
                        if text is None:
                            text = ""
                        if not isinstance(text, str):
                            return self._json({"ok": False, "error": "请求格式不对"}, 400)
                        return self._json(actions.send(con, app.cfg, app.conns, app.cards(), item_id, text))
                    if how == "edit":
                        title, action = body.get("title"), body.get("action")
                        if not isinstance(title, str) or not isinstance(action, str):
                            return self._json({"ok": False, "error": "请求格式不对"}, 400)
                        r = actions.edit_todo(con, item_id, title, action)
                        return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条" else 404)
                    if how == "card":
                        card = body.get("card")
                        if not isinstance(card, str):
                            return self._json({"ok": False, "error": "请求格式不对"}, 400)
                        r = actions.set_item_card(con, app.cards(), item_id, card)
                        return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条" else 404)
                    if how == "go":   # 去办：开办理对话，或者接着说一句（可以带本人贴的图片、文件）
                        text = body.get("text", "")
                        files = uploads(body.get("files"))
                        if not isinstance(text, str) or files is None:
                            return self._json({"ok": False, "error": "请求格式不对"}, 400)
                        if isinstance(files, str):
                            return self._json({"ok": False, "error": files}, 413)
                        r = app.talks.start(item_id, text, files) if files else app.talks.start(item_id, text)
                        return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条" else 404)
                    if how in ("skill", "skill-draft"):   # 存成技能：先整理草稿，本人改过再存
                        r = (skills.save(con, app.cfg, app.cards(), item_id, body) if how == "skill"
                             else skills.draft(con, app.cfg, app.cards(), app.llm, item_id))
                        return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条" else 404)
                    if how in ("merge", "split"):
                        into = body.get("into")
                        if how == "merge" and not isinstance(into, str):
                            return self._json({"ok": False, "error": "请求格式不对"}, 400)
                        r = actions.merge(con, item_id, into) if how == "merge" else actions.split(con, item_id)
                        return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条" else 404)
                    if how == "reopen":
                        r = actions.reopen(con, item_id)
                        return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条" else 404)
                    t = talk.latest(con, item_id)
                    if t and t["status"] == "running" and how in ("done", "drop"):   # 本人关掉了，别再办
                        app.talks.stop(t["id"])
                    r = actions.finish(con, app.cards(), item_id, how, body.get("reason", ""), cfg=app.cfg)
                    return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条" else 404)
                m = re.fullmatch(r"/api/talks/(\d+)/(stop|reveal)", self.path)
                if m:
                    tid, how = int(m.group(1)), m.group(2)
                    r = app.talks.stop(tid) if how == "stop" else reveal(app.cfg, tid)
                    return self._json(r, 200 if r["ok"] or r["error"] != "找不到这次办理" else 404)
                m = re.fullmatch(r"/api/talks/(\d+)/open", self.path)
                if m:
                    path = body.get("path")
                    if not isinstance(path, str) or not path:
                        return self._json({"ok": False, "error": "请求格式不对"}, 400)
                    r = open_file(app.cfg, int(m.group(1)), path)
                    return self._json(r, 200 if r["ok"] else 404)
                m = re.fullmatch(r"/api/asks/(\d+)/(approve|deny)", self.path)
                if m:
                    reply = body.get("reply", "")
                    if not isinstance(reply, str):
                        return self._json({"ok": False, "error": "请求格式不对"}, 400)
                    r = app.talks.answer(int(m.group(1)), m.group(2) == "approve", reply)
                    return self._json(r, 200 if r["ok"] or r["error"] != "找不到这一步" else 404)
                m = re.fullmatch(r"/api/grants/([0-9a-f]{12})/drop", self.path)
                if m:
                    r = perms.drop(app.cfg, m.group(1))
                    return self._json(r, 200 if r["ok"] else 404)
                m = re.fullmatch(r"/api/proposals/([\w-]+)/(accept|reject)", self.path)
                if m:
                    pid, how = m.groups()
                    text = body.get("text")
                    if text is not None and not isinstance(text, str):
                        return self._json({"ok": False, "error": "请求格式不对"}, 400)
                    fields = {k: body[k] for k in proposals.MEMORY_FIELDS if k in body}
                    if not all(isinstance(v, str) for v in fields.values()):
                        return self._json({"ok": False, "error": "请求格式不对"}, 400)
                    r = (proposals.accept(con, app.cfg, app.cards(), pid, text=text, fields=fields) if how == "accept"
                         else proposals.reject(con, pid))
                    return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条提议" else 404)
                m = re.fullmatch(r"/api/meetings/([\w-]{1,60})/(me|find|todo)", self.path)
                if m and "meetings" in app.conns:
                    mid, how = m.groups()
                    r = (meetings.set_me(con, app.cfg, mid, body.get("speaker")) if how == "me" else meetings.find(con, app.cfg, mid) if how == "find"
                         else meetings.add_todo(con, app.cfg, mid, body.get("text"), body.get("keys", [])))
                    return self._json(r, 200 if r["ok"] else 404 if r["error"] == "找不到这场会" else 400)
                r = self._admin(body)
                if r is not None:
                    return self._json(r, 200 if r["ok"] else 404 if r["error"].startswith("找不到") else 400)
                if self.path == "/api/settings/mail" and "mail" in app.conns:
                    r = mail_settings.save(app.cfg, body)
                    return self._json(r, 200 if r["ok"] else 400)
                if self.path == "/api/settings/mail/test" and "mail" in app.conns:
                    return self._json(app.conns["mail"].check())
                if self.path in ("/api/settings/outlook/browser", "/api/settings/outlook/sync") and "mail" in app.conns and not app.cfg.guest:
                    r = outlook_browser.manual(app, con, self.path.endswith("/browser"))
                    return self._json(r, 200 if r["ok"] else 400)
                m = re.fullmatch(r"/api/settings/outlook/(login|enable|disconnect)", self.path)
                if m and "mail" in app.conns and not app.cfg.guest:
                    r = outlook_auth.change(app.cfg, m[1], body, self.server.server_port)
                    return self._json(r, 200 if r["ok"] else 400)
                if self.path == "/api/memory":
                    r = remember(app.cfg, body.get("text"), body.get("type", "fact"))
                    return self._json(r, 200 if r["ok"] else 400)
                m = re.fullmatch(r"/api/memory/versions/([0-9a-f]{7,40})/revert", self.path)
                if m:
                    from . import dream
                    r = dream.revert(app.cfg, m.group(1))
                    return self._json(r, 200 if r["ok"] else 409)
                m = re.fullmatch(r"/api/memory/([^/]{1,80})/(done|drop|delete|edit|reopen|restore)", self.path)
                if m and memory_mod._valid_name(m.group(1)):
                    name, how = m.groups()
                    if how == "edit":
                        r = memory_mod.edit(app.cfg, name, body, _today())
                        return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条记忆" else 404)
                    if how == "restore":
                        ok = memory_mod.restore(app.cfg, name, _today())
                        return self._json({"ok": True} if ok else {"ok": False, "error": "找不到这条记忆"}, 200 if ok else 404)
                    ok = memory_mod.reopen_commitment(con, app.cfg, name) if how == "reopen" else (memory_mod.close_commitment(con, app.cfg, name, "done" if how == "done" else "dropped") if how != "delete"
                          else memory_mod.delete(app.cfg, name))
                    return self._json({"ok": True} if ok else {"ok": False, "error": "找不到这条记忆"}, 200 if ok else 404)
                if self.path.startswith("/api/memory/"):
                    return self._json({"ok": False, "error": "找不到这条记忆"}, 404)
                m = re.fullmatch(r"/api/cards/([\w-]+)/auto", self.path)
                if m:   # 让它自己做 / 收回 / 以后这类直接办：权限规则里的 Start(技能)
                    return self._json(actions.set_card_auto(con, app.cfg, app.cards(), m.group(1), body.get("on")))
                if self.path == "/api/pull":
                    if not settings.ready(app.cfg):
                        return self._json({"ok": False, "error": "先在「账号」里接好账号"})
                    if store.meta_get(con, "paused") == "1":
                        return self._json({"ok": False, "error": "已暂停"})
                    all_cards, card_errors = app.cards_and_errors()
                    threading.Thread(target=pipeline.run_pull, daemon=True,
                                     args=(app.cfg, app.conns, all_cards, app.llm),
                                     kwargs={"log": lambda *_: None, "card_errors": card_errors}).start()
                    return self._json({"ok": True})
                if self.path == "/api/pause":
                    store.meta_set(con, "paused", "0" if store.meta_get(con, "paused") == "1" else "1")
                    con.commit()
                    return self._json(state_json(con, app.cfg))
                self._json({"error": "not found"}, 404)
            finally:
                con.close()

    return Handler


class Server(ThreadingHTTPServer):
    allow_reuse_address = not oslib.WIN      # Windows 上这个选项会让两个程序占同一个端口


def make_server(app, port=None):
    return Server(("127.0.0.1", app.cfg.port if port is None else port), make_handler(app))
