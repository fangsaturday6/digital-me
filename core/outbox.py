"""发件箱的 dispatcher（docs/ALWAYS-ON.md 第 8 节）：serve 里一个线程，每 5 秒看一次。

- 重发：办理时 send 确定没发出去、又是临时故障的（连不上、通讯录一时查不了、WAS 报送达失败），
  按 1、5、30 分钟重发 3 次。重发的结果写成事件交回那件事，由它接着判断；彻底没发成、结果没确认的另外提醒本人「出错了」。
  结果没确认的一律不重发（可能已经到了对方那里）。事情关了、本人叫停了，就不再重发。
- 给本人的提醒：夜里攒下的，过了夜里并成一条推（攒和节奏本身在 notify.send 里）。
- 日报（kind=digest）：到点交到页面。
发件箱每一行由谁写：send 工具（发成、没发成、排着重发都记一笔）；给本人的提醒（kind=notify：推出去的、夜里攒下的、
只进日报的）；日报（kind=digest）。"""
import json
import threading
import time
import traceback

from . import inbox, notify, rule_records, store

GAPS = (60, 300, 1800)   # 第 1、2、3 次重发离上一次多久（秒）
EVERY = 5


def _when(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def after_sent(con, item_id, r, to, args, now):
    """发出去以后：拼给智能体看的一句话；要等回复的登记在等 + 跟进定时器。args 是 send 的参数（follow_up_hours 已核对过）。"""
    out = f"已经发给{r['to']}（{r['by']}）" + (f"，抄送{'、'.join(r['cc'])}" if r.get("cc") else "") + f"，实际发出的原文：{r['text']}"
    if args.get("await_reply"):
        due = now + int(float(args["follow_up_hours"]) * 3600)
        t = inbox.add_timer(con, item_id, due, args.get("follow_up") or f"{r['to']}还没回，跟进一下", now=now)
        inbox.add_await(con, item_id, r["to"], to if "@" in to else "", r.get("by", ""), t.get("id", 0), now=now)
        out += f"。已登记在等{r['to']}回复：他之后在企微或邮件里回的话会转给这件事；{_when(due)} 还没回会叫你跟进"
        if not t["ok"]:
            out += f"（跟进没设上：{t['error']}）"
    return out


def queue(con, item_id, args, r, now):
    """send 临时没发出去：排进发件箱，1 分钟后重发。返回给智能体的话。"""
    to = str(args.get("to") or "").strip()
    con.execute("insert into outbox(item_id,kind,channel,to_name,text,status,error,at,tries,next_at,args) "
                "values(?,?,?,?,?,?,?,?,?,?,?)",
                (item_id, "reply", "", to, str(args.get("text") or "")[:2000], "retry", r.get("error", ""), now,
                 0, now + GAPS[0], json.dumps(args, ensure_ascii=False)))
    return (f"这次没发出去（{r.get('error') or '临时故障'}），工作台会在 1 分钟、5 分钟、30 分钟后自动重发，最多 3 次；"
            "发出去了或者彻底没发成都会转告你。不要自己再发同一句，这件事先按「还没发出去」办。")


class Dispatcher:
    def __init__(self, cfg, conns, log=print, notify_fn=notify.send, wake=lambda: None, sleep=time.sleep):
        self.cfg, self.conns, self.log = cfg, conns, log
        self.notify, self.wake, self.sleep = notify_fn, wake, sleep
        self.thread = None

    def con(self):
        return store.connect(self.cfg.db_path)

    def start(self):
        if self.thread is None:
            self.recover()
            self.thread = threading.Thread(target=self._loop, daemon=True, name="me-outbox")
            self.thread.start()

    def _loop(self):
        while True:
            time.sleep(EVERY)
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def recover(self):
        """服务重启：正在重发的那条结果不知道，当成没确认，不再发。"""
        con = self.con()
        try:
            rows = con.execute("select * from outbox where status='sending'").fetchall()
            for r in rows:
                self._end(con, r, "unknown", r["tries"], "重发到一半服务重启了，发出去没有不知道，先别重发，去企微或邮箱里看一眼",
                          int(time.time()))
            con.commit()
            return len(rows)
        finally:
            con.close()

    def tick(self, now=None):
        """到点的重发都发一遍；夜里攒的提醒到点并成一条推。返回这一拍重发了几条。"""
        now = int(now or time.time())
        con = self.con()
        try:
            try:
                notify.flush(self.cfg, con, conns=self.conns, log=self.log, now=now)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            rows = con.execute("select * from outbox where status='retry' and next_at<=? order by id", (now,)).fetchall()
            n = 0
            for r in rows:
                n += self._digest(con, r, now) if r["kind"] == "digest" else self._one(con, r, now)
            return n
        finally:
            con.close()

    def _digest(self, con, row, now):
        from . import report
        report.deliver(con, self.cfg, row, now, conns=self.conns)
        return 1

    def _one(self, con, row, now):
        from . import talk
        it, t = store.get_item(con, row["item_id"]), talk.latest(con, row["item_id"])
        if not it or it["status"] != "open" or (t is not None and t["status"] == "stopped"):
            con.execute("update outbox set status='dropped' where id=?", (row["id"],))   # 事情关了、叫停了：不再发
            con.commit()
            return 0
        tries = row["tries"] + 1
        if not con.execute("update outbox set status='sending', tries=? where id=? and status='retry'",
                           (tries, row["id"])).rowcount:
            return 0
        con.commit()
        a = json.loads(row["args"] or "{}")
        if why := rule_records.reply_hold(con, self.cfg, row["item_id"], a.get("to") or ""):
            self._end(con, row, "failed", tries, why, now)
            con.commit()
            self.wake()
            return 1
        try:
            r = talk.say(con, self.cfg, self.conns, row["item_id"], a.get("text"), a.get("to") or "",
                         sleep=self.sleep, mail=a.get("mail"), files=a.get("files") or ())
        except Exception as e:  # noqa: BLE001  发到一半出了异常：结果不明
            traceback.print_exc()
            r = {"ok": False, "unknown": True, "error": f"重发时出错了（{type(e).__name__}），发出去没有不知道，先别重发"}
        if r.get("ok"):
            out = after_sent(con, row["item_id"], r, a.get("to") or "", a, now)
            con.execute("update outbox set status='sent', channel=?, to_name=?, error='' where id=?",
                        (r.get("by", ""), r.get("to") or row["to_name"], row["id"]))
            self._event(con, row, tries, f"之前没发出去的那条，工作台第 {tries} 次重发成功了：{out}", now)
            con.commit()
            self.wake()
            return 1
        if r.get("retry") and not r.get("unknown") and tries < len(GAPS):
            con.execute("update outbox set status='retry', next_at=?, error=? where id=?",
                        (now + GAPS[tries], r.get("error", ""), row["id"]))
            con.commit()
            return 1
        self._end(con, row, "unknown" if r.get("unknown") else "failed", tries, r.get("error") or "没发出去", now)
        con.commit()
        self.wake()
        return 1

    def _end(self, con, row, status, tries, error, now):
        """彻底没发成或结果不明：记账、交回那件事、提醒本人。"""
        con.execute("update outbox set status=?, error=? where id=?", (status, error, row["id"]))
        who = row["to_name"] or "对方"
        if status == "unknown":
            text = f"重发给{who}的那条（{row['text'][:80]}）结果没确认：{error}"
        else:
            text = (f"发给{who}的那条（{row['text'][:80]}）重发了 {tries} 次还是没发出去：{error}。"
                    f"换个办法还是告诉{self.cfg.me}，你来定")
        self._event(con, row, tries, text, now)
        it = store.get_item(con, row["item_id"])
        try:
            self.notify(self.cfg, "出错了", f"{(it['title'] if it else '') or '办事'}：发给{who}的话"
                        + ("结果没确认" if status == "unknown" else "没发出去"),
                        key=f"outbox:{row['id']}", item=row["item_id"], con=con, conns=self.conns, log=self.log,
                        kind="error")
        except Exception:  # noqa: BLE001
            traceback.print_exc()

    @staticmethod
    def _event(con, row, tries, text, now):
        inbox.put(con, f"outbox:{row['id']}:{tries}", inbox.part_of(row["item_id"]), "outbox", now, text=text)
