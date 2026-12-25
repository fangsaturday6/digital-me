"""办事时给智能体用的工具，跑在 serve 进程里（凭证代理，docs/ALWAYS-ON.md 5.1）。

密钥只在这个进程里；智能体只看到工具名、参数和返回的一段话。要不要本人点，由 talk.Manager 的闸门回调决定（gate）。
每个工具自己开库连接：它们跑在这次 run 的线程里。"""
import asyncio
import hashlib
import json
import time

from claude_agent_sdk import create_sdk_mcp_server, tool

from . import inbox, outbox, sites, store
from .sort import HISTORY
from . import progress as progress_mod
from . import memory as memory_mod

SERVER = "me"
PREFIX = f"mcp__{SERVER}__"
MAX_HOURS = 24 * 30


def name(n):
    return PREFIX + n


def _ok(text):
    return {"content": [{"type": "text", "text": text}]}


def _bad(text):
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _hours(v):
    try:
        h = float(v)
    except (TypeError, ValueError):
        return None
    return h if 0 < h <= MAX_HOURS else None


def _when(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


SEND = {"type": "object", "properties": {
    "text": {"type": "string", "description": "要发的话，以本人的名义、按本人的说话方式写；只发附件可以不写"},
    "files": {"type": "array", "items": {"type": "string"},
              "description": "附件：这件事文件夹里的文件路径（相对路径，如 发张三/截图.png；本人贴进来的在 本人发的/ 里）。"
                             "企微里图片（png/jpg/webp）按图片发、其他按文件发，每个不超过 10MB，最多 9 个；邮件放进附件"},
    "to": {"type": "string", "description": "收件人：公司同事姓名（发企微）或邮箱地址（发邮件）；不写 = 发给这件事来源会话里的人（资料里写着是谁，只限企微来的事）"},
    "cc": {"type": "array", "items": {"type": "string"}, "description": "邮件才有：抄送的邮箱地址。回邮件时原来往来的人该知道的就带上"},
    "reply_to": {"type": "string", "description": "邮件才有：接着哪封回，写资料里那封信前面的编号（如 信3fa2c1），会带上原来那串的信头和「Re: 主题」；不写就新起一封"},
    "subject": {"type": "string", "description": "邮件才有：新起一封时的主题；回信不用写"},
    "quote": {"type": "boolean", "description": "邮件才有：回信下面附不附那封原信（像邮箱里点回复那样），不写就附"},
    "await_reply": {"type": "boolean", "description": "要等对方回复（比如等审批、等对方给东西）就写 true；他之后在任何渠道回的话都会转给这件事"},
    "follow_up_hours": {"type": "number", "description": "await_reply 时必填：多少小时没回就提醒你跟进"},
    "follow_up": {"type": "string", "description": "到点没回要做什么，比如「催一下」「告诉本人」"}}}
LATER = {"type": "object", "properties": {
    "hours": {"type": "number", "description": "多少小时后（可以是小数）"},
    "what": {"type": "string", "description": "到点要做什么"}}, "required": ["hours", "what"]}
WAIT = {"type": "object", "properties": {
    "person": {"type": "string", "description": "在等谁：公司同事姓名（和他在企微、邮件里显示的名字一样）"},
    "email": {"type": "string", "description": "他的邮箱地址，知道就写，邮件里认人更准"},
    "hours": {"type": "number", "description": "多少小时还没等到就叫你跟进"},
    "what": {"type": "string", "description": "等他什么，到点没等到要做什么，比如「等他批，没批就提醒本人」"}},
    "required": ["person", "hours", "what"]}
PROGRESS = {"type": "object", "properties": {
    "status": {"type": "string", "enum": ["done", "doing", "dropped"],
               "description": "done：你实际办完、查过结果、该告诉的人也告诉了；dropped：确认别人已办好、已取消或不用办；doing：还等本人、等别人、有一步没成或没确认"},
    "result": {"type": "string", "description": "一句话：办成了什么，或者还差什么"},
    "done_list": {"type": "string", "description": "做完了哪几步（外部的东西写指针：单号、链接、消息编号）"},
    "left": {"type": "string", "description": "还剩哪几步"},
    "pitfalls": {"type": "string", "description": "这件事里踩过的坑、要注意的"},
    "next": {"type": "string", "description": "下一步做什么、等谁"}}, "required": ["status", "result"]}


FILES_MAX, FILE_BYTES = 9, 10 * 1024 * 1024


def attachments(root, files):
    """send 的附件换成绝对路径：只能是这件事文件夹里的文件，每个不超过 10MB。不行就返回一句说明。"""
    from .talk import file_list
    names = file_list(files)
    if len(names) > FILES_MAX:
        return f"一次最多发 {FILES_MAX} 个附件"
    root, out = root.resolve(), []
    for n in names:
        try:
            p = (root / n).resolve()
            ok = p.is_relative_to(root) and p.is_file()
        except (OSError, ValueError, RuntimeError):
            ok = False
        if not ok:
            return f"附件「{n}」不在这件事的文件夹里，写文件夹里的相对路径"
        size = p.stat().st_size
        if not 0 < size <= FILE_BYTES:
            return f"附件「{n}」{'是空的' if not size else '超过 10MB'}，发不了"
        out.append(p)
    return out


SPECS = [   # (名字, 说明, 参数)；改了任何一处，旧的办理会话会另起新会话（talk.Manager._tools_changed）
    ("send", "给人发消息（企微或邮件），以本人的名义。要等对方回复时写 await_reply 和跟进时间。", SEND),
    ("later", "过一段时间再叫你回来看这件事（跟进）。每件事最多 3 个。", LATER),
    ("wait_for", "不发消息、只登记在等某人（比如审批人在邮件抄送里、不方便催）。他之后在任何渠道说的话会转给这件事。", WAIT),
    ("later_cancel", "取消一个跟进。", {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}),
    ("progress", "每次停下来前调一次：这件事办完了没有、一句话结果，再写做完了、还剩、坑、下一步。"
         "工作台按它决定归不归到「办完」，下次接着办时把这份进度带给你。", PROGRESS),
    ("remember", "快捷记一句话的记忆（直接写进记忆文件夹，和用 Write 写记忆文件一样）。"
         "本人的偏好和纠正用 feedback，业务规则和系统入口用 fact。",
         {"type": "object", "properties": {"type": {"type": "string", "enum": ["feedback", "fact"]},
                                           "text": {"type": "string"}}, "required": ["type", "text"]}),
    ("recall", "按名字或关键词查记忆全文。",
         {"type": "object", "properties": {"query": {"type": "string", "description": "记忆的名字，或几个关键词"}},
          "required": ["query"]}),
    ("search_history", "查以前的聊天、邮件、会议原文（按人、关键词、时间），每条注明出自哪个会话。",
         HISTORY),
    ("submit", "在网页上点提交、保存、确认这类会改线上数据的按钮之前调一次，留个记录。",
         {"type": "object", "properties": {"site": {"type": "string", "description": "网站域名"},
                                           "what": {"type": "string", "description": "要提交什么：对象、改动，写全"}},
          "required": ["site", "what"]}),
    ("login", "专用浏览器窗口里要登录时用：程序用本人存好的账号登录那个网站，密码不经过你。登好后回原来的标签刷新页面接着办。",
         {"type": "object", "properties": {"site": {"type": "string", "description": "网站的名字或域名"}}, "required": ["site"]}),
    ("not_mine", "转给你的某条回复其实不是回这件事的：退回去，按新消息处理。",
         {"type": "object", "properties": {"msg": {"type": "string", "description": "那条消息的编号"}},
          "required": ["msg"]}),
]
VERSION = hashlib.sha1(json.dumps(SPECS, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def build(mgr, tid, item_id):
    """这次 run 用的工具：(给 SDK 的服务, {完整工具名: 处理函数})。mgr：talk.Manager；tid：办理对话 id。"""
    cfg, conns = mgr.cfg, mgr.conns

    def db():
        return store.connect(cfg.db_path)

    def _send(args):
        from . import talk
        text, to = str(args.get("text") or "").strip(), str(args.get("to") or "").strip()
        files = attachments(talk.talk_dir(cfg, tid) / "work", args.get("files"))
        if isinstance(files, str):
            return _bad(files)
        if not text and not files:
            return _bad("写上要发的话，或者要发的附件")
        wait = bool(args.get("await_reply"))
        hours = _hours(args.get("follow_up_hours"))
        if wait and hours is None:
            return _bad("要等回复的，写上 follow_up_hours：多少小时没回就跟进（最多 30 天）")
        con = db()
        try:
            mail = {k: args.get(k) for k in ("cc", "reply_to", "subject", "quote")}
            r = talk.say(con, cfg, conns, item_id, text, to, mail=mail, files=files)
            now = int(time.time())
            if not r.get("ok") and r.get("retry") and not r.get("unknown"):   # 确定没发出去的临时故障：交给发件箱重发
                out = outbox.queue(con, item_id, {"text": text, "to": to, "mail": mail, "files": [str(f) for f in files], "await_reply": wait,
                                                  "follow_up_hours": hours, "follow_up": args.get("follow_up")}, r, now)
                con.commit()
                return _ok(out)
            status = "sent" if r.get("ok") else "unknown" if r.get("unknown") else "failed"
            con.execute("insert into outbox(item_id,kind,channel,to_name,text,status,error,at) values(?,?,?,?,?,?,?,?)",
                        (item_id, "reply", r.get("by", ""), r.get("to") or to, (r.get("text") or text)[:2000], status,
                         "" if r.get("ok") else r.get("error", ""), now))
            if not r.get("ok"):
                con.commit()
                return _bad(r.get("error") or "没发出去")
            out = outbox.after_sent(con, item_id, r, to, {"await_reply": wait, "follow_up_hours": hours,
                                                          "follow_up": args.get("follow_up")}, now)
            con.commit()
            return _ok(out)
        finally:
            con.close()

    def _later(args):
        hours = _hours(args.get("hours"))
        what = str(args.get("what") or "").strip()
        if hours is None or not what:
            return _bad("写清楚多少小时后（最多 30 天）、到点做什么")
        con = db()
        try:
            due = int(time.time() + hours * 3600)
            r = inbox.add_timer(con, item_id, due, what)
            con.commit()
            return _ok(f"好，{_when(due)} 叫你：{what}（跟进编号 {r['id']}）") if r["ok"] else _bad(r["error"])
        finally:
            con.close()

    def _wait_for(args):
        person, hours = str(args.get("person") or "").strip(), _hours(args.get("hours"))
        email = str(args.get("email") or "").strip()
        what = str(args.get("what") or "").strip()
        if not person or hours is None or not what:
            return _bad("写清楚在等谁、多少小时（最多 30 天）、等他什么")
        con = db()
        try:
            now = int(time.time())
            due = now + int(hours * 3600)
            t = inbox.add_timer(con, item_id, due, what, now=now)
            inbox.add_await(con, item_id, person, email if "@" in email else "", "", t.get("id", 0), now=now)
            con.commit()
            return _ok(f"已登记在等{person}：他之后在企微或邮件里说的话会转给这件事；{_when(due)} 还没等到会叫你"
                       + ("" if t["ok"] else f"（跟进没设上：{t['error']}）"))
        finally:
            con.close()

    def _later_cancel(args):
        con = db()
        try:
            r = inbox.cancel_timer(con, item_id, args.get("id") or 0)
            con.commit()
            return _ok("取消了") if r["ok"] else _bad(r["error"])
        finally:
            con.close()

    def _progress(args):
        mgr.progress(tid, "doing", "")   # 新进度无效或写不进去时，不沿用之前的关单决定
        st, res = args.get("status"), " ".join(str(args.get("result") or "").split())[:60]
        if st not in PROGRESS["properties"]["status"]["enum"] or not res:
            return _bad("status 写 done、doing 或 dropped，result 写一句话")
        con = db()
        try:
            it = store.get_item(con, item_id)
        finally:
            con.close()
        if it:
            progress_mod.write(cfg, it, st, res, **{k: args.get(k) for k, _ in progress_mod.FIELDS})
            mgr.progress(tid, st, res)
        return _ok("记下了，下次接着办时会带上这份进度")

    def _remember(args):
        from . import talk
        con = db()
        try:
            r = talk.note(con, cfg, item_id, args.get("type"), args.get("text"))
            return _ok(f"记下了：{r['text']}") if r["ok"] else _bad(r["error"])
        finally:
            con.close()

    def _recall(args):
        q = str(args.get("query") or args.get("name") or "").strip()
        return _ok(json.dumps(memory_mod.search(cfg, q), ensure_ascii=False, indent=1)) if q else _bad("写上要查的名字或关键词")

    def _search_history(args):
        from . import sort, talk
        con = db()
        try:
            item = store.get_item(con, item_id)
        finally:
            con.close()
        if not item:
            return _bad("找不到这件事，无法确定可查询的记录")
        # 由事项来源确定查询范围。只有不关联任何来源或会话的个人查询可以跨邮箱。
        conv = item["conv"] or ("" if item["source"] else None)
        work = talk.talk_dir(cfg, tid) / "work"
        return _ok(sort.history(db, cfg, args.get("person"), args.get("keyword"), args.get("days"), conv=conv, work=work))

    def _submit(args):
        return _ok("可以提交了，提交完独立查一遍结果")

    def _login(args):
        r = sites.login(cfg, args.get("site"))
        return _ok(r["text"]) if r["ok"] else _bad(r["text"])

    def _not_mine(args):
        con = db()
        try:
            r = inbox.not_mine(con, item_id, str(args.get("msg") or ""))
            con.commit()
            return _ok("退回去了，会按新消息处理") if r["ok"] else _bad(r["error"])
        finally:
            con.close()

    def wrap(fn):
        async def run(args):
            try:
                return await asyncio.to_thread(fn, args if isinstance(args, dict) else {})
            except Exception as e:  # noqa: BLE001
                mgr.log(f"工具出错 {fn.__name__}：{type(e).__name__}: {e}")
                return _bad("这一步出错了，没做成")
        return run

    fns = {"send": _send, "later": _later, "wait_for": _wait_for, "later_cancel": _later_cancel, "progress": _progress,
           "remember": _remember, "recall": _recall, "search_history": _search_history, "submit": _submit, "login": _login, "not_mine": _not_mine}
    tools = [tool(n, d, sch)(wrap(fns[n])) for n, d, sch in SPECS]
    return create_sdk_mcp_server(name=SERVER, version="1.0", tools=tools), {name(t.name): t.handler for t in tools}
